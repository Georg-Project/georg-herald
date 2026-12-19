# Herald Backlog

## V1 implementation slices

All V1 slices (PRs #1–#6) are complete and merged as of the V1 release.

### PR 1 — Repository bootstrap and core skeleton ✔ complete

- AGPL license, README, contributor guide, durable docs and ADRs
- Python 3.12 package skeleton, settings, crypto primitives, database models and initial migration
- Telephony and ChMS protocol seams plus offline telephony mock
- FastAPI `/healthz`, Docker, Compose, CI, and foundational tests

### PR 2 — Standalone auth, settings, and admin shell ✔ complete

- Local login, password hashing, active-user enforcement, role authorization
- Initial admin provisioning and break-glass-safe recovery flow
- Church settings UI, encrypted Plivo credential storage, caller-ID onboarding status
- Audit-safe log formatting and base Jinja layout

### PR 3 — Recipients, ChMS imports, and DNC ✔ complete

- Pasted text, generic CSV, and auto-detected Realm CSV import providers
- Phone normalization, deduplication, encrypted persistence, HMAC lookup
- Shared channel-aware DNC UI, manual add/remove/reactivate, export
- Recipient retention/purge job foundation

### PR 4 — Audio and blast composition ✔ complete

- Upload/record audio, ffmpeg normalization, duration extraction, signed playback URLs
- Blast draft wizard, recipient preview, DNC exclusions, SMS segment calculation, cost estimate
- Explicit confirmation, caps, cancellation, and read-only detail views

### PR 5 — Plivo execution and webhooks ✔ complete

- Production Plivo telephony adapter and signature verification
- MPC voice execution, participant-speak restart handling, callbacks, retry-safe state machine
- SMS execution, delivery callbacks, STOP/UNSTOP mirroring, 10DLC gating
- Cost reconciliation, spend-cap enforcement, recipient purge completion, operational smoke tests

### PR 6 — Web UI, full app wiring, and end-to-end tests ✔ complete

- Server-rendered Jinja2 UI: local login, dashboard, church settings, audio library with in-browser recorder, blast composer with two-step confirmation, live blast detail with emergency cancel, DNC management and CSV export
- CSRF protection on all state-changing routes, fail-closed role guards (VIEWER/SENDER/ADMIN), suspended-entitlement read-only enforcement with DNC export preserved
- Full FastAPI wiring: SQLite WAL engine, lazy BYO Plivo credential resolution, lifespan PII purge, opt-in Platform OIDC login/logout/callback
- Unique per-call MPC room names and a dedicated voice test-call webhook with voicemail-restart and teardown
- End-to-end test coverage of every UI flow with zero Georg Platform environment variables

## V2 roadmap

### Live Realm partner API

Implement and certify `RealmApiProvider` with ACS partner credentials, incremental sync, rate-limit handling, field mapping, and conflict visibility. Keep CSV and pasted-text ingestion fully supported.

### Georg-managed Plivo sub-accounts

Add an external Georg-managed telephony implementation using Platform-provisioned Plivo sub-accounts. Keep billing, provisioning, and account orchestration outside this repository while exposing only telephony operations through `TelephonyProvider`.

### Platform metered spend caps

Integrate Platform entitlement/metering data for hosted customers so organization-level spend caps can complement local blast caps. Standalone deployments continue using local caps only.

### Additional V2 candidates

- Household-aware recipient grouping and duplicate resolution
- Scheduled and recurring announcements
- Multi-language message templates
- Delivery analytics and per-number reputation guidance
- Encrypted backup export/import tooling
