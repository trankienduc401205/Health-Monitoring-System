"""Explicit Telegram getUpdates transport for Health Monitor registration.

Importing this module never starts polling. Call ``run_telegram_polling`` with
an already configured Flask application and a shutdown event.
"""

from __future__ import annotations

import ctypes
import hashlib
import json
import os
import re
import threading
import urllib.error
import urllib.request
from contextlib import AbstractContextManager
from ctypes import wintypes

from server import open_database, process_telegram_update


GET_UPDATES_TIMEOUT_SECONDS = 25
HTTP_TIMEOUT_SECONDS = 35
MAX_RESPONSE_BYTES = 1_048_576
MAX_UPDATES_PER_REQUEST = 20
MAX_BACKOFF_SECONDS = 30
BOT_USERNAME_PATTERN = re.compile(r"^[A-Za-z0-9_]{5,32}$")
ERROR_ALREADY_EXISTS = 183


class TelegramPollingError(RuntimeError):
    """Base class for non-sensitive polling failures."""


class TelegramPollingConflict(TelegramPollingError):
    """A webhook or another getUpdates consumer owns the Bot update stream."""


class TelegramPollingConfigurationError(TelegramPollingError):
    """The explicitly started worker is not safely configured."""


class TelegramPollingResponseError(TelegramPollingError):
    """Telegram returned a non-conforming response."""


class TelegramPollingNetworkError(TelegramPollingError):
    """A transient HTTP or network failure occurred."""


class TelegramPollingProcessingError(TelegramPollingError):
    """An update could not be committed locally."""


class WindowsBotPollingMutex(AbstractContextManager):
    """Hold one Windows named mutex for a Bot username in this logon session."""

    def __init__(self, bot_username):
        normalized = bot_username.lstrip("@").casefold()
        if BOT_USERNAME_PATTERN.fullmatch(normalized) is None:
            raise TelegramPollingConfigurationError("invalid_bot_username")
        digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()
        self.name = f"Local\\HealthMonitorTelegramPolling-{digest}"
        self._kernel32 = None
        self._handle = None

    def __enter__(self):
        if os.name != "nt":
            raise TelegramPollingConfigurationError("windows_mutex_required")
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        kernel32.CreateMutexW.argtypes = (
            wintypes.LPVOID,
            wintypes.BOOL,
            wintypes.LPCWSTR,
        )
        kernel32.CreateMutexW.restype = wintypes.HANDLE
        kernel32.ReleaseMutex.argtypes = (wintypes.HANDLE,)
        kernel32.ReleaseMutex.restype = wintypes.BOOL
        kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
        kernel32.CloseHandle.restype = wintypes.BOOL

        ctypes.set_last_error(0)
        handle = kernel32.CreateMutexW(None, True, self.name)
        if not handle:
            raise TelegramPollingConfigurationError("mutex_acquisition_failed")
        if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
            kernel32.CloseHandle(handle)
            raise TelegramPollingConflict("polling_consumer_already_running")
        self._kernel32 = kernel32
        self._handle = handle
        return self

    def __exit__(self, _exception_type, _exception, _traceback):
        if self._handle is not None:
            self._kernel32.ReleaseMutex(self._handle)
            self._kernel32.CloseHandle(self._handle)
            self._handle = None
        self._kernel32 = None
        return False


def next_persisted_update_offset(app):
    """Return one greater than the largest transactionally processed update."""
    with app.app_context(), open_database() as connection:
        row = connection.execute("""
            SELECT COALESCE(MAX(update_id) + 1, 0) AS next_offset
            FROM telegram_webhook_updates
        """).fetchone()
    return int(row["next_offset"])


class TelegramPollingWorker:
    """Sequential, explicitly controlled Telegram getUpdates consumer."""

    def __init__(
        self,
        app,
        stop_event=None,
        opener=None,
        mutex_factory=WindowsBotPollingMutex,
    ):
        self.app = app
        self.stop_event = stop_event or threading.Event()
        self.opener = opener or urllib.request.urlopen
        self.mutex_factory = mutex_factory
        self.token = app.config.get("TELEGRAM_BOT_TOKEN")
        self.bot_username = (app.config.get("TELEGRAM_BOT_USERNAME") or "").lstrip("@")
        if not isinstance(self.token, str) or not self.token:
            raise TelegramPollingConfigurationError("bot_token_missing")
        if BOT_USERNAME_PATTERN.fullmatch(self.bot_username) is None:
            raise TelegramPollingConfigurationError("invalid_bot_username")

    def _request_updates(self, offset):
        request_body = json.dumps({
            "offset": offset,
            "limit": MAX_UPDATES_PER_REQUEST,
            "timeout": GET_UPDATES_TIMEOUT_SECONDS,
            "allowed_updates": ["message"],
        }).encode("utf-8")
        request_object = urllib.request.Request(
            f"https://api.telegram.org/bot{self.token}/getUpdates",
            data=request_body,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with self.opener(request_object, timeout=HTTP_TIMEOUT_SECONDS) as response:
                status = getattr(response, "status", None)
                if status is None:
                    status = response.getcode()
                response_body = response.read(MAX_RESPONSE_BYTES + 1)
        except urllib.error.HTTPError as error:
            if error.code == 409:
                raise TelegramPollingConflict("telegram_consumer_conflict") from None
            if 500 <= error.code < 600:
                raise TelegramPollingNetworkError("telegram_server_error") from None
            raise TelegramPollingResponseError("telegram_http_rejected") from None
        except (OSError, TimeoutError):
            raise TelegramPollingNetworkError("telegram_network_error") from None
        except Exception:
            raise TelegramPollingNetworkError("telegram_transport_error") from None

        if status == 409:
            raise TelegramPollingConflict("telegram_consumer_conflict")
        if not isinstance(status, int) or not 200 <= status < 300:
            if isinstance(status, int) and 500 <= status < 600:
                raise TelegramPollingNetworkError("telegram_server_error")
            raise TelegramPollingResponseError("telegram_http_rejected")
        if len(response_body) > MAX_RESPONSE_BYTES:
            raise TelegramPollingResponseError("telegram_response_too_large")
        try:
            payload = json.loads(response_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            raise TelegramPollingResponseError("telegram_response_invalid") from None
        if not isinstance(payload, dict):
            raise TelegramPollingResponseError("telegram_response_invalid")
        if payload.get("ok") is not True:
            if payload.get("error_code") == 409:
                raise TelegramPollingConflict("telegram_consumer_conflict")
            raise TelegramPollingResponseError("telegram_response_rejected")
        updates = payload.get("result")
        if not isinstance(updates, list) or len(updates) > 100:
            raise TelegramPollingResponseError("telegram_updates_invalid")
        return updates

    def _process_batch(self, updates, offset):
        previous_update_id = None
        for update in updates:
            if self.stop_event.is_set():
                break
            if not isinstance(update, dict):
                raise TelegramPollingResponseError("telegram_update_invalid")
            update_id = update.get("update_id")
            if not isinstance(update_id, int) or isinstance(update_id, bool):
                raise TelegramPollingResponseError("telegram_update_invalid")
            if update_id < offset:
                raise TelegramPollingResponseError("telegram_update_before_offset")
            if previous_update_id is not None and update_id <= previous_update_id:
                raise TelegramPollingResponseError("telegram_updates_unordered")
            try:
                with self.app.app_context():
                    _result, status = process_telegram_update(update)
            except Exception:
                raise TelegramPollingProcessingError("local_update_processing_failed") from None
            if status >= 500:
                raise TelegramPollingProcessingError("local_update_processing_failed")
            offset = update_id + 1
            previous_update_id = update_id
        return offset

    def run(self):
        offset = next_persisted_update_offset(self.app)
        backoff_seconds = 1
        with self.mutex_factory(self.bot_username):
            while not self.stop_event.is_set():
                try:
                    updates = self._request_updates(offset)
                    offset = self._process_batch(updates, offset)
                    backoff_seconds = 1
                except TelegramPollingNetworkError:
                    self.app.logger.warning(
                        "telegram_polling reason=network_error retry_seconds=%s",
                        backoff_seconds,
                    )
                    if self.stop_event.wait(backoff_seconds):
                        break
                    backoff_seconds = min(
                        backoff_seconds * 2,
                        MAX_BACKOFF_SECONDS,
                    )
        return offset


def run_telegram_polling(app, stop_event=None):
    """Explicit public entry point; callers own startup and shutdown policy."""
    return TelegramPollingWorker(app, stop_event=stop_event).run()

