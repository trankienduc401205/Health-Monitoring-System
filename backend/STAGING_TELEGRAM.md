# Health Monitor Telegram staging

## Safety properties

- `HEALTH_MONITOR_STAGING_DATABASE` is mandatory and must be absolute.
- The launcher rejects the production filename `health_monitor.db` and its exact path.
- An existing database must contain `environment_metadata: environment=staging`.
- A production copy or arbitrary SQLite file is rejected before Flask initializes it.
- Google Sheets synchronization is always disabled in staging.
- A newly created staging database starts with zero devices and therefore contains no production Device API Key.
- Secrets are read from environment variables and are never printed by the launcher.

## Prepare configuration in PowerShell

Use a dedicated empty directory and do not copy `health_monitor.db` or any backup into it.

```powershell
$env:HEALTH_MONITOR_STAGING_DATABASE = 'D:\HealthMonitor-Staging\health_monitor_staging.db'
$env:HEALTH_MONITOR_STAGING_HOST = '127.0.0.1'
$env:HEALTH_MONITOR_STAGING_PORT = '8001'
$env:SESSION_COOKIE_SECURE = '1'
```

Load the following through a secret manager or masked input, not literal commands saved in shell history:

```text
HEALTH_MONITOR_SECRET_KEY
HEALTH_MONITOR_OTP_SECRET
TELEGRAM_BOT_TOKEN
TELEGRAM_BOT_USERNAME
TELEGRAM_WEBHOOK_SECRET
```

Flask, OTP and webhook secrets must be different and contain at least 32 characters.

## Initialize and validate staging

From the project directory:

```powershell
python -B .\staging_server.py --check
```

The report must show:

- `google_sheets_sync_enabled: false`
- `integrity_check: ok`
- `foreign_key_violations: 0`
- all required tables, columns and indexes present
- `device_count: 0` for a new staging database
- no Telegram configuration errors before real testing

## Start the local staging server

```powershell
python -B .\staging_server.py --run
```

The default listener is `127.0.0.1:8001`. Put an HTTPS reverse proxy or approved tunnel in front of it. Do not expose the Flask development server directly to the internet.

Register the public HTTPS URL ending in `/api/telegram/webhook` with Telegram `setWebhook`, and pass the exact `TELEGRAM_WEBHOOK_SECRET` as `secret_token`. Perform this step manually with secret-aware tooling; never put the Bot Token in command-line history or commit it.

## End-to-end checklist

1. Confirm the staging path and marker; confirm production Flask is not using this code.
2. Confirm Google Sheets sync is disabled and staging has no device rows.
3. Open `/register` in one browser session.
4. Register a unique staging Username and Password.
5. Confirm `pending_registrations` has one pending row and no `users`/`patients` row was created.
6. Click **Liên kết Telegram** and open the deep-link in a private Telegram chat.
7. Confirm the Web UI changes to **Đã liên kết Telegram**.
8. Confirm the six-digit OTP arrives only in that private chat.
9. Enter a wrong OTP once and confirm the remaining-attempt message.
10. Confirm resend is blocked for 60 seconds.
11. Resend after cooldown and confirm the old OTP no longer works.
12. Enter the new OTP and confirm account activation.
13. Confirm exactly one row exists in `users`, `patients` and `telegram_accounts`.
14. Confirm no rows were created in `devices` or `measurement_sessions`.
15. Log in with Username/Password and confirm no OTP is requested again.
16. Confirm Dashboard shows only the new empty health profile.
17. Confirm no production measurement, Device ID, API key or BN004 data is present.
18. Test duplicate webhook delivery and confirm no duplicate account is created.
19. Remove the staging webhook after the test window.

## OTP delivery/commit risk

The current send flow calls Telegram while holding the SQLite transaction, then stores the OTP digest and commits. If Telegram accepts the message but SQLite update or commit fails afterward, the user can receive an OTP that the database cannot validate. The database rolls back and the user can request a new OTP, so no account is incorrectly activated, but the experience is confusing and can produce an extra message.

Before production, implement a durable two-phase delivery outbox or equivalent design:

1. Persist an OTP issuance/delivery job atomically.
2. Deliver through a worker with an idempotency key.
3. Mark the issuance delivered only after Telegram succeeds.
4. Allow verification only for the delivered issuance.
5. Expire and securely discard undelivered jobs.

Do not store plaintext OTP in the outbox. If a recoverable payload is required, encrypt it with a dedicated key and short retention, or redesign delivery around a one-time derived value.

## Cleanup after testing

- Stop the staging server and HTTPS tunnel.
- Remove the Telegram webhook.
- Revoke or rotate staging-only secrets if exposed.
- Keep or delete the staging database according to the test record policy.
- Never copy staging users, Telegram identities or device keys into production.
