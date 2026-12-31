# Herald V1 Architecture

Herald is a self-contained church phone and SMS broadcast application. A church can run one instance for itself, connect its own Plivo account, import recipients, record or upload audio, estimate cost, enforce consent and do-not-contact controls, and send voice or SMS broadcasts.

## System components

### FastAPI application

The application is a Python 3.12 FastAPI service with server-rendered Jinja2 administrative UI. It owns authentication, settings, recipient imports, audio management, blast composition/confirmation, webhook ingestion, status views, and DNC management. `/healthz` exposes boot status, whether the instance is operating in `standalone` or `platform` mode, and idle-shutdown readiness fields (`idle_safe`, `active_blasts`, `in_flight_recipients`, and `wedged_blasts`).

The UI is progressively enhanced with [HTMX](https://htmx.org) 2.x, vendored locally at `src/herald/web/static/htmx.min.js` (0BSD, see `HTMX-LICENSE.txt` alongside) and served from `/static/htmx.min.js` — never from an external CDN, consistent with the zero-external-network boot rule. `hx-boost="true"` on `<body>` makes navigation and form submissions swap page content without full reloads while every route keeps working identically without JavaScript. Links that leave the origin or return downloads (`/auth/oidc/login`, `/logout` — which may redirect to an external IdP end-session endpoint — `/source.tar.gz`, `/dnc/export.csv`) carry `hx-boost="false"`, and destructive confirmation uses `hx-confirm` (with an `onsubmit` fallback that defers to `hx-confirm` whenever HTMX is loaded, so the prompt survives HTMX failing to load yet never double-fires). Inline template scripts are IIFE-wrapped so repeated HTMX swaps never hit `const`/`let` redeclaration errors.

Three hardening choices in the `htmx-config` meta deserve note: `historyCacheSize: 0` plus `refreshOnHistoryMiss: true` means HTMX never snapshots pages (which can contain recipient phone numbers or one-off recording links) into persistent `localStorage`, at the cost of a server round trip on back/forward navigation; the `responseHandling` table swaps 4xx/5xx responses so server-rendered error output (e.g. the re-rendered 401 login page) is never silently dropped; and in-browser recorder scripts publish their active microphone stream to `window.__heraldActiveStream` so the global `htmx:beforeRequest` listener can release the microphone when a boosted navigation would otherwise strand it mid-recording.

### SQLite WAL database

Each deployment is one isolated SQLite database per church. SQLite runs with `journal_mode=WAL` and `foreign_keys=ON`. Alembic migrations are the only schema-management mechanism. The database stores users, church/provider settings, audio metadata, DNC entries, blast definitions, recipient state, delivery state, caps, and purge deadlines. Database files and uploads live under the configured data directory and are excluded from git.

### Audio pipeline

Users upload audio or record it in the browser. Uploaded media is stored in the data directory, normalized when needed with ffmpeg, duration-probed, and represented as an `AudioAsset`. Plivo playback uses short-lived HMAC-signed HTTPS media URLs rather than public permanent object URLs. Raw media belongs to the church and remains local to the deployment.

The in-browser recorder uses inline scripts and plays back in-progress recordings through `blob:` object URLs. The reference Caddy reverse proxy (`deploy/Caddyfile`) therefore sets a Content-Security-Policy of `script-src 'self' 'unsafe-inline'` and `media-src 'self' blob:` (plus restrictive defaults elsewhere); any alternative reverse proxy must permit the same or the recorder will break.

### Dial-in phone recording (DEC-005 v3)

Administrators can alternatively record audio by calling a phone number: `POST /audio/dial-in/start` creates a short-lived `dialin_recording_sessions` row keyed by an HMAC PIN hash (plaintext PINs are never stored), and the caller navigates a Plivo XML IVR — enter PIN, record (max 300 s), then `1` listen again, `2` re-record, `3` save — that feeds the same ffmpeg normalization pipeline as uploads and ends as a normal `AudioAsset` with `source=recording`. Two modes are supported: standalone BYO Plivo DID (every webhook verifies `X-Plivo-Signature-V3` with the church's own auth token) and hosted shared-router mode (a tiny private router carrying zero audio/church data `<Redirect>`s calls to Herald, which verifies an HMAC `entry_token` plus a 60-second-freshness `router_sig` and binds the first `CallUUID`). Subsequent turns in both modes require a `CallUUID`-bound HMAC `step_token`. `RecordUrl` downloads are SSRF-restricted to an explicit Plivo media allowlist with no redirects and the 20 MB audio cap. The full security model, router v1 contract, and alternatives are in [ADR 0004](adr/0004-dial-in-phone-recording-and-router-seam.md). The feature is hidden and inert unless `HERALD_DIALIN_NUMBER` is configured.

### Guest and standing recording submissions (ADR 0005)

Herald also supports unauthenticated, moderator-reviewed recording submission. A rotatable standing 6-digit phone code, a rotatable unlisted `/drop/{token}` web drop-box, and single-use `/record/{token}` request links (24/48/72 hour TTL) all feed the same **Pending Recordings (Inbox)** queue. Guest web pages are unauthenticated, return `Cache-Control: no-store` and `Referrer-Policy: no-referrer`, validate a stateless HMAC form token, and expose no existing audio, blast, recipient, or settings data. When `HERALD_DIALIN_NUMBER` is configured, bearer-link pages can also mint an on-demand one-time phone PIN valid for the normal PIN TTL.

Pending submissions are validated and normalized through the same `AudioService` ffmpeg pipeline (20 MB cap, 16 kHz mono MP3, `loudnorm`) but are stored separately under `data/audio/inbox/`. They are structurally unavailable to blasts because they are not `AudioAsset` rows. A sender or administrator with write entitlement reviews signed inbox previews on `/audio`, optionally edits the title, and either approves the submission into the permanent audio library or discards it. Phone callers hear a random 3-digit confirmation number digit-by-digit; moderators see it as `#XXX`.

Plaintext standing codes, drop-box tokens, and request tokens are shown once and never persisted or logged. Herald stores only domain-separated HMAC-SHA256 hashes (`standing-pin:`, `dropbox-token:`, `req-token:`, `standing-entry:`, and `inbox-media:` for signed preview URLs). In standalone mode the existing PIN verification endpoint falls back to the standing code hash. In shared-router mode the additive v1.1 seam registers standing mappings with `"standing": true` and `"ttl_seconds": None`; `/webhooks/plivo/voice/record/standing-enter` verifies that `channel_id` and the standing token match the active registration, plus a 60-second-fresh `router_sig` over `{channel_id}:{call_uuid}:{ts}`. Rotation and disable invalidate router registrations. Abuse and storage guardrails are `HERALD_INBOX_MAX_PENDING` (20), `HERALD_INBOX_MAX_PER_HOUR` (10), and `HERALD_INBOX_RETENTION_DAYS` (7); the hourly purge deletes expired pending MP3s. The complete security model is in [ADR 0005](adr/0005-guest-and-standing-recording-submissions.md).

### Telnyx BYO provider (ADR 0006)

Herald supports Telnyx as an alternative BYO telephony provider selected per church in Settings (`church_settings.telephony_provider`, default `plivo`). The `LazyTelephonyProvider` facade dispatches every telephony operation to `ByoPlivoProvider` or `ByoTelnyxProvider` per operation, so provider switches need no restart. Telnyx has no MPC primitive, so voice blasts emulate it with per-call named Call Control conferences: `conference.participant.speak.started` events drive Herald's exact existing early-speaking restart heuristic (never AMD). Telnyx webhooks verify Ed25519 signatures (`telnyx-signature-ed25519` over `{timestamp}|{body}`, 300-second replay window) fail-closed against the church's encrypted public key. The dial-in recording IVR is mirrored in TeXML at `/webhooks/telnyx/voice/record/answer` using the same `DialInRecordingService`/`GuestRecordingService` pipeline. Recording downloads additionally allow HTTPS `*.telnyx.com` hosts and Telnyx S3 recording bucket paths. The full decision record, capability gaps (no carrier-side DND reconciliation parity), and rejected alternatives are in [ADR 0006](adr/0006-telnyx-byo-telephony-provider.md).

### Plivo MPC voice engine

Voice delivery uses Plivo Multiparty Call (MPC) as the primary mechanism. Calls use `stay_alone=true` so the MPC remains alive while voicemail detection and restart decisions occur. `participant-speak-events` webhooks (`ParticipantSpeakStart` and `ParticipantSpeakStop`) give a timing signal that lets Herald restart audio within an early detection window when the recipient side begins speaking. The default policy is a 20-second early window and at most 3 restarts; both are configurable. Native answering-machine detection remains a fallback because it is simpler but introduces live-human delay and add-on cost.

### Plivo SMS engine

**Voice-only default (owner-approved 2026-12-26).** Herald starts voice-only: `HERALD_SMS_ENABLED` defaults to `false`. All SMS code, schema, migrations, and webhooks remain intact; setting `HERALD_SMS_ENABLED=true` restores full SMS functionality. When SMS is disabled: the composer renders a voice-only form (no SMS channel option, body, segment counter, or 10DLC warning); the onboarding checklist hides the `SMS (A2P 10DLC)` readiness card and inbound SMS webhook copy box; Settings hides the entire SMS card; the DNC add form omits the `sms` channel option. Enforcement is fail-closed server-side, never UI-only: direct `POST /blasts/draft` with `channel=sms`, `GET`/`POST` blast confirmation (the confirm POST is Herald's start action — there is no separate `/start` route), `POST /settings` with `action=check_10dlc`, and `POST /dnc/add` with `channel=sms` each return HTTP `403`; submitted `sms_from_number` is ignored when saving settings; `BlastOrchestrator` rejects creating or starting an SMS blast even for pre-existing drafts; startup SMS DND reconciliation is skipped entirely (no outbound Plivo SMS polling).

SMS uses the same provider seam and recipient pipeline. Before send, Herald estimates GSM-7/UCS-2 segmentation and cost, checks configured spend caps, and gates US sending on A2P 10DLC readiness. Plivo inbound `STOP` and `UNSTOP` webhooks are mirrored into the shared channel-aware DNC list when Herald is awake. Plivo also enforces those keywords carrier-side while Herald sleeps: blocked outbound SMS is rejected at zero cost with `error_code=200`. Herald paginates outbound `error_code=200` message metadata at startup and before SMS blasts, mirrors each matching sender's `to_number` into SMS DNC, and advances a sender-scoped `last_sms_reconciled_at` watermark atomically. Pre-blast reconciliation uses the draft's saved sender rather than the currently configured sender. Live SMS status callbacks with `ErrorCode=200` are mirrored immediately. Reconciliation is best-effort because Plivo remains the enforcement layer; a missed `UNSTOP` while asleep can leave a conservative local opt-out until a later live webhook or admin action.

### ChMS ingestion

Recipient import is isolated behind `ChMSProvider`. V1 supports pasted text, auto-detected Realm CSV exports, generic CSV, and a feature-flagged Realm API stub. Providers normalize names, raw phone strings, phone type, source, and external IDs. Normalization, validation, hashing, deduplication, DNC exclusion, and blast/UI behavior remain provider-independent.

### Shared channel-aware DNC list

DNC is shared across blasts and aware of `voice`, `sms`, or `all` channels. Entries are keyed by deterministic HMAC phone hash and store the E.164 number only encrypted. Sources include manual administrative action, voice DTMF opt-out, and SMS `STOP`. Reactivation through SMS `UNSTOP` or explicit admin action deactivates the exclusion while preserving an audit-friendly record.

### Blast safety controls

A blast is drafted, previewed, cost-estimated, and explicitly confirmed before execution. Controls include maximum recipients (default 500), maximum estimated spend per blast (default $25), configurable calls-per-second pacing (default 2.0), A2P readiness gates, DNC exclusion counts, duplicate handling, and per-recipient failure capture. Actual billed amounts are reconciled when provider callbacks expose them.

## Standalone-first versus Georg Platform boundary

Herald implements Georg `DEC-002`: standalone deployment is the default and must remain fully functional without external Georg services. Authentication defaults to local administrator-managed accounts. There are no required Platform variables, network calls, licensing checks, or hidden dependencies.

OIDC integration is opt-in under `DEC-003` v2 and is disabled by default. Administrators may select the **Georg** preset or a **custom OIDC issuer** through environment variables or the encrypted Settings UI persistence. Both modes use Authorization Code + PKCE, single-use browser-bound state and nonce, issuer discovery, and cached offline RS256/ES256 JWKS verification. Local break-glass authentication remains available in every mode.

The Georg preset pins the configured `org_id`; tokens for another organization are rejected. Herald queries `GET /v1/orgs/{org_id}/entitlements/herald` fail-closed, maps only recognized Platform roles, and uses RP-Initiated Logout where supported. A `suspended` entitlement means read-only access plus DNC export; it must not permit sending or destructive changes. Custom OIDC requires `email_verified=true`, optionally enforces one email domain, preserves existing local roles, and provisions new users only as viewers. Custom mode remains `standalone` and performs no Platform entitlement dependency.

Paid hosting orchestration, billing, metered spend caps, and Georg-managed Plivo sub-accounts remain external to this public AGPL repository. The telephony protocol is the seam that can later admit an externally managed provider implementation without coupling core blast logic to Platform.

## Church onboarding (DEC-004 v1)

Georg `DEC-004` defines two onboarding paths for the same Herald software:

- **Georg-hosted (Day-1 default):** the Georg operator concierge-provisions each church — organization and enabled products in Georg Platform, a per-church org-scoped OIDC client, isolated always-on service endpoints on Georg-managed subdomains (Herald at `https://<slug>-herald.app.georg.church`), and one Org-Admin invite link. Hosted churches initially bring their own Plivo account (BYO Plivo), preserving the `TelephonyProvider` seam for future Georg-managed sub-accounts. Voice works on day 1; SMS sits behind the A2P 10DLC readiness checklist. Nothing in this path is required by the software in this repository: provisioning, billing, and hosting orchestration remain outside it.
- **Hybrid self-hosted:** a church may self-host Herald and either keep it fully standalone (OIDC `Disabled`) or attach it to the Georg Platform login through the `DEC-003` v2 selector (`Georg` preset or `Custom OIDC URL`), retaining the local break-glass admin. Migrating from hosted to self-hosted (or back) is a configuration change with zero data loss in either direction.

## Georg-hosted versus self-hosted availability

Georg-hosted Herald is operated **always-on** for instant responsiveness and uninterrupted provider webhooks. The optional idle-shutdown mechanism is for self-hosted installations only.

A self-hosted host may sleep when `python -m herald.idle_check` or `/healthz` reports `idle_safe=true`: no non-stale blast has recipients in `QUEUED`, `DIALING`, `ANSWERED`, or `VOICEMAIL_RESTARTED`. `HERALD_IDLE_SANITY_TIMEOUT_MINUTES` (default 120) bounds the blast age that can hold a host awake; older wedged blasts are counted as `wedged_blasts` so operators can investigate them, but they cannot keep the machine awake indefinitely. Sleeping does not bypass SMS consent enforcement because Plivo blocks stopped recipients carrier-side; startup and pre-blast reconciliation mirror the resulting zero-cost `error_code=200` blocks into local DNC before further SMS sends.

The reference watchdog in `deploy/` hardens this further: it requires a configurable number of **consecutive** idle checks (default 3, persisted across timer runs and reset on any busy check or error) so a transient gap between blasts never triggers premature shutdown, enforces a **minimum host uptime** grace window (default 600 seconds) so a freshly booted host never powers off before an administrator can log in, supports `--dry-run` for validation, and is fail-safe — it never shuts anything down unless `HERALD_IDLE_SHUTDOWN_COMMAND` is deliberately configured. See the [self-hosting runbook](runbooks/self-hosting.md#availability-model-and-optional-idle-shutdown).

## PII minimization and data protection

- Plivo credentials, Realm configuration, and phone numbers are encrypted at rest using Fernet keys derived from `HERALD_SECRET_KEY` with HKDF/SHA-256.
- DNC matching and recipient deduplication use HMAC-SHA256 phone hashes so lookup values are deterministic but not reversible without the instance key.
- Blast recipients have a configured retention TTL (default 14 days). After completion and `purge_recipients_after`, recipient rows are purged or minimized while aggregate blast metrics remain.
- Logs must contain hashes or opaque identifiers, never raw phone numbers. Provider UUIDs may be logged for reconciliation.
- Secrets are never committed. `.env` is ignored, and examples contain only placeholders.

## Webhook security

Plivo webhooks must be HTTPS. Every webhook is authenticated with Plivo `X-Plivo-Signature-V3` validation before state mutation. Media playback URLs use short-lived HMAC signatures and expire quickly. Webhook handlers are idempotent because provider retries are normal; state transitions key on provider call/message UUIDs.

## Deployment topology

The standard V1 deployment is one container serving HTTP internally, SQLite on a persistent local volume, and a reverse proxy such as Caddy or a Cloudflare Tunnel terminating public HTTPS. The same process serves the UI, provider webhooks, and signed audio URLs. Background sending can start in-process for V1, but execution state must be persisted before dispatch so restarts can resume or safely mark incomplete work.

## AGPL Corresponding Source distribution

Herald is licensed `AGPL-3.0-only`. To satisfy the AGPL-3.0 §13 Corresponding Source offer for network users, the Docker image build creates a deterministic gzip tarball at `/app/source.tar.gz` with `scripts/build_source_tarball.py`. The unauthenticated `GET /source.tar.gz` route serves that artifact as `application/gzip` with a versioned attachment filename, and every page footer links to it as **Source Code**. `HERALD_SOURCE_TARBALL_PATH` overrides the artifact location (default `/app/source.tar.gz`). Outside Docker, local development normally has no artifact and the route returns `404` unless one is built locally with `python scripts/build_source_tarball.py --source-dir . --output source.tar.gz` and referenced by that setting.

The builder includes the durable repository source needed to rebuild and operate Herald while excluding version-control metadata, runtime databases and data directories, bytecode and caches, key material, and environment files. `.env.example` and `deploy/.env.prod.example` remain included because they contain placeholders only.

## Failure principles

- Configuration is fail-closed for Platform entitlement and webhook validation.
- Cost or recipient-cap uncertainty blocks confirmation rather than silently sending.
- Provider errors are recorded per recipient without exposing phone numbers in logs.
- Database migrations are transactional where SQLite permits and tested in CI.
