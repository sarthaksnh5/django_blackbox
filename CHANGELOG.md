# Changelog

## 0.2.0

A security and reliability release, plus document logging. Read
**Upgrading from 0.1.x** before installing.

### Security

- The admin escapes every stored value. Request bodies, headers and
  stacktraces could previously run script in an admin's browser.
- Redaction now covers headers, query strings, JSON, form and multipart
  bodies, response bodies and model snapshots, recursively. It matches by
  word (`refreshToken`, `X-Refresh-Token`), masks JWTs wherever they appear,
  and ships a much larger default list (OTP, PIN, API keys, cookies, session
  and CSRF tokens, client secrets). `REDACT_FIELDS` / `REDACT_HEADERS` now
  extend the defaults; `REDACT_REPLACE_DEFAULTS` restores the old behaviour.
- `create_error_response` no longer sends the stacktrace to the client.
- Session keys are stored as SHA-256 hashes, and the API no longer returns them.
- Incoming `X-Request-ID` must be a valid UUID; `TRUST_REQUEST_ID_HEADER`
  turns it off.
- `NUM_PROXIES` picks the client IP from the trusted end of `X-Forwarded-For`.
- The curl export shell-quotes every argument.
- The REST API's permission class is applied correctly (it was not a list).
- Activity rows are read-only in the admin; only superusers can delete them.

### Fixes

- Incident numbers are numeric past `INCIDENT-9999`, and concurrent
  workers no longer collide (row lock plus retry).
- Bodies with NUL bytes, binary uploads and file downloads no longer fail
  to save. Binary content is replaced by a short description.
- Multipart uploads are no longer read into memory by `BodyCaptureMiddleware`.
- Streaming responses are never consumed by the logger.
- DRF exceptions are linked to their activity row, and are captured once.
- The DRF handler marks the transaction for rollback on unhandled errors.
- `IGNORE_EXCEPTIONS` matches by prefix and also applies to error responses.
  Exceptions Django turns into 4xx (404, 403, 400) are never incidents.
- Change tracking records the real "before" (read from the database), never
  loads deferred fields, tracks deletes, and resets its context after every
  request.
- `prune_incidents` prints its status breakdown correctly.

### Added

- **Document logging.** Uploaded files and file responses are described on
  every activity row. With `DOCUMENT_STORE = True` they are saved to
  `DOCUMENT_STORAGE` (default storage, a `STORAGES` alias, or a
  `{"BACKEND", "OPTIONS"}` dict) as `RequestDocument` rows. Files are deleted
  with their activity. Downloads are admin-only, gated by
  `DOCUMENT_ACCESS_CALLABLE` (default: the `download_requestdocument`
  permission, so superusers).
- `prune_activity` command (`--older-than`, `--batch-size`, `--dry-run`) and
  `ACTIVITY_RETENTION_DAYS`.
- `DATABASE_ALIAS` for all writes.
- `TRACKED_MODELS`, `UNTRACKED_MODELS`, `UNTRACKED_FIELDS`,
  `ACTIVITY_TRACK_MODEL_CHANGES`.
- System checks for migration setup, status-code rules, middleware order,
  database alias, storage and redaction.
- Unknown `DJANGO_BLACKBOX` keys raise `ImproperlyConfigured`.
- Settings changes in tests (`override_settings`) are picked up.
- `py.typed`, GitHub Actions CI.

### Removed

- Migrations are no longer shipped (see below).
- Django 3.2 to 4.1 support. Django 4.2 or newer is required.
- The `ulid` extra (it was never used).

## Upgrading from 0.1.x

1. Create a migrations package in your project and point Django at it:

   ```python
   MIGRATION_MODULES = {"django_blackbox": "myproject.blackbox_migrations"}
   ```

2. Copy the migration files your database has **already applied** into that
   package, unchanged. They are in your current install, for example
   `site-packages/django_blackbox/migrations/`. Check with
   `python manage.py showmigrations django_blackbox`.
3. Upgrade the package, then run `python manage.py makemigrations django_blackbox`.
   From 0.1.4 the only change is a new `RequestDocument` table.
4. `python manage.py migrate`, and commit the migrations package.
5. If you set `CAPTURE_STATUS_CODES` to include 2xx or 4xx, consider
   `[(500, 599)]`; `manage.py check` warns about it.
6. Schedule `python manage.py prune_activity` daily.
