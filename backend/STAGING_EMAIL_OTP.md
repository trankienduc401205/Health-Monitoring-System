# Health Monitor Email OTP staging

> Compatibility-mode reference. Telegram is the default registration channel.
> Enable Email explicitly with `REGISTRATION_VERIFICATION_CHANNEL=email` only in
> an isolated compatibility test configuration.

## Safety properties

- Set `HEALTH_MONITOR_STAGING_DATABASE` to an absolute path that does not use the
  production filename `health_monitor.db`.
- Existing SQLite files are accepted only when marked with
  `environment_metadata: environment=staging`.
- Google Sheets synchronization is forced off and a new staging database starts
  without devices or production API keys.
- Secrets are read from environment variables and are not printed by the launcher.

## Configuration

Set non-secret values in PowerShell:

```powershell
$env:HEALTH_MONITOR_STAGING_DATABASE = 'D:\HealthMonitor-Staging\health_monitor_staging.db'
$env:HEALTH_MONITOR_STAGING_HOST = '127.0.0.1'
$env:HEALTH_MONITOR_STAGING_PORT = '8001'
$env:SESSION_COOKIE_SECURE = '1'
$env:HEALTH_MONITOR_SMTP_HOST = 'smtp.gmail.com'
$env:HEALTH_MONITOR_SMTP_PORT = '587'
$env:HEALTH_MONITOR_SMTP_USE_TLS = '1'
$env:HEALTH_MONITOR_SMTP_USE_SSL = '0'
```

Load these values through a secret manager or masked input, not shell history:

```text
HEALTH_MONITOR_SECRET_KEY
HEALTH_MONITOR_OTP_SECRET
HEALTH_MONITOR_SMTP_USERNAME
HEALTH_MONITOR_SMTP_PASSWORD
HEALTH_MONITOR_SMTP_FROM
```

For Gmail, use a dedicated staging account and an App Password. Do not use the
normal Google account password. Flask and OTP secrets must differ and each must
contain at least 32 characters.

## Check and run

```powershell
python -B .\staging_server.py --check
python -B .\staging_server.py --run
```

Before running, require `integrity_check: ok`, zero foreign-key violations,
Google Sheets disabled, all required schema checks true and no Email configuration
errors. The local listener defaults to `127.0.0.1:8001`.

## End-to-end checklist

1. Register a unique Username, Email and Password.
2. Confirm only a pending registration exists before OTP verification.
3. Confirm the six-digit OTP arrives at the registered Email only.
4. Verify a wrong code increments attempts and five failures lock the issuance.
5. Verify resend is blocked for 60 seconds and invalidates the previous code.
6. Verify the valid code creates exactly one patient and one user with the same
   normalized Email, without a Telegram account, device or measurement session.
7. Log in using Username and Password and confirm no OTP is requested again.
8. Confirm no BN004 or production measurement data is present.

## Delivery/commit risk

SMTP delivery currently occurs before the SQLite transaction commits. If SMTP
accepts the message and the later commit fails, the recipient can receive an OTP
that the database cannot validate. The database rolls back, so this cannot activate
an incomplete account, but the user must request another code.

Before production, use a durable delivery outbox or equivalent two-phase design.
Do not store plaintext OTP; use a short-lived encrypted delivery payload when a
recoverable payload is unavoidable.
