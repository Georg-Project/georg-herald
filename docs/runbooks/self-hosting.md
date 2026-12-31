# Self-hosting Runbook

## Docker Compose deployment

1. Create a host directory and copy `docker-compose.yml` and `.env.example` into it.
2. Copy `.env.example` to `.env` and set:
   - `HERALD_SECRET_KEY`: a long random value used for encryption and URL signing. Back it up with the database; losing it makes encrypted credentials and phone fields unreadable.
   - `HERALD_BASE_URL`: the public HTTPS URL Plivo can reach, for example `https://herald.example.org`.
   - optionally `HERALD_DATABASE_URL` and `HERALD_DATA_DIR` if not using defaults.
   - optionally `HERALD_IDLE_SANITY_TIMEOUT_MINUTES` (default 120) and `HERALD_SMS_RECONCILE_LOOKBACK_DAYS` (default 30).
   - optionally `HERALD_SMS_ENABLED` (default `false`). Herald starts voice-only: SMS composer controls, 10DLC readiness, SMS DNC entries, and startup SMS reconciliation are inactive until you opt in with `HERALD_SMS_ENABLED=true`. All SMS code and schema are preserved either way; only set this once you intend to complete A2P 10DLC registration (see the checklist below).
   - optionally `HERALD_SOURCE_TARBALL_PATH` (default `/app/source.tar.gz`) if the AGPL source artifact is stored elsewhere.
3. Start the service:

```bash
docker compose up -d --build
docker compose exec herald alembic upgrade head
```

SQLite and uploaded media are persisted in `./data` through the `./data:/app/data` volume.

## AGPL source tarball

The Docker build embeds the AGPL-3.0 §13 Corresponding Source artifact at `/app/source.tar.gz`. Herald serves it without authentication at `GET /source.tar.gz` as `application/gzip` with a versioned attachment filename; the footer on every page links to it as **Source Code**. Keep this route publicly reachable through the reverse proxy.

The tarball builder deliberately excludes `.git`, runtime `data/` and database files, environment files containing local configuration, key material, virtual environments, and tool caches. Placeholder-only `.env.example` and `deploy/.env.prod.example` are included.

Outside Docker or in local development, `/source.tar.gz` returns `404` unless you build and configure an artifact explicitly:

```bash
python scripts/build_source_tarball.py --source-dir . --output source.tar.gz
HERALD_SOURCE_TARBALL_PATH=./source.tar.gz uvicorn herald.web.app:create_app --factory
```

## HTTPS webhooks

Plivo webhooks and audio playback require a stable public HTTPS base URL.

### Caddy

Example reverse proxy:

```caddy
herald.example.org {
    reverse_proxy 127.0.0.1:8000
}
```

Caddy obtains and renews certificates automatically when DNS points to the host and ports 80/443 are reachable.

A production-ready Caddyfile ships in `deploy/Caddyfile` (used by `docker-compose.prod.yml`). Beyond reverse proxying it sets a Content-Security-Policy that the in-browser audio recorder depends on: `script-src 'self' 'unsafe-inline'` for the recorder's inline scripts and `media-src 'self' blob:` for playback of in-progress recordings. If you write your own reverse proxy configuration instead, preserve those two allowances or recording and playback preview will silently break.

### Cloudflare Tunnel

Create a tunnel, route `herald.example.org` to `http://localhost:8000`, and run `cloudflared` on the host. Use the public tunnel hostname as `HERALD_BASE_URL`. Keep the tunnel token outside the repository.

## Telephony provider selection

Herald supports two bring-your-own telephony providers: **Telnyx** (default) and **Plivo** ([ADR 0006](../adr/0006-telnyx-byo-telephony-provider.md)). **New installations use Telnyx**: Plivo is hidden from the Settings UI (owner decision, 2026-12-31) because Plivo gates SMS behind an enterprise tier most churches cannot use. Existing installations that already configured Plivo credentials before this change keep Plivo as their provider and retain the Plivo credential UI. The Telnyx setup below is the primary documented path; the Plivo sections apply only to legacy Plivo installations.

## BYO Telnyx onboarding (primary path)

Herald uses a focused two-step setup funnel: until setup completes, signed-in administrators are taken straight to the setup page (other signed-in users see a "setup in progress" message) and the rest of the app stays locked.

1. In the Telnyx portal (Mission Control → Keys & Credentials), create or copy an **API key**.
2. **Step 1 — initial setup:** on the setup page enter the API key and the church's ordinary US phone number (for example `512-555-0100`; Herald normalizes 10-digit, 11-digit, and `+1` forms automatically and displays US numbers as `XXX-XXX-XXXX`). The church number is encrypted and remembered immediately, but remains unverified until the OTP flow below.
3. Click **Save**. Saving automatically runs Telnyx auto-configuration — there is no separate button. Herald validates the key, fetches the account webhook Public Key automatically, and idempotently creates (or updates) on your Telnyx account:
   - the outbound voice profile `Georg Herald Outbound` (US-only),
   - the Call Control application `Georg Herald Voice` with its webhook pointed at this installation — its id is saved as your connection ID automatically,
   - the TeXML dial-in application `Georg Herald Dial-In` pointed at this installation's dial-in answer URL.
   Herald then handles the dial-in number. If the Telnyx account has no existing numbers, it automatically buys the closest available US local number to the church number and binds it to the TeXML app. If the account already has numbers, Herald shows an inline picker instead: choose an existing number or choose purchase of the closest new local number, then click **Confirm number**. Re-running is safe: same-named applications are patched, never duplicated. Inline replacement keys are saved only after auto-configuration succeeds, so a mistyped replacement key can never overwrite working saved credentials.
   *Advanced/manual alternative:* the **Settings → Advanced** tab holds the manual overrides (connection ID, webhook Public Key, manual dial-in number, custom TeXML wake URL, read-only webhook URLs) behind a warning banner — they should not normally be needed because Save configures everything automatically.
4. **Step 2 — caller ID verification:** if the church phone number is already verified on the Telnyx account, Herald detects this during auto-configuration (`GET /v2/verified_numbers`) and skips this step entirely. Otherwise the app stays locked on the verification interface: pick **Call** or **SMS**, optionally enter a DTMF extension (for office phone trees), click **Send verification code**, then enter the code Telnyx delivers and click **Confirm & set as Caller ID**. On success the number becomes the verified default caller ID automatically and the full app unlocks. Once verified, the verification interface is hidden — Settings shows the church number as `XXX-XXX-XXXX` with a Verified badge. Changing the church phone number later resets it to unverified and re-gates the app until the new number is verified.
5. SMS (when enabled) sends through Telnyx `/v2/messages`. Note Telnyx has no carrier-side DND reconciliation equivalent to Plivo's `error_code=200` sync; STOP keyword enforcement differs — see [ADR 0006](../adr/0006-telnyx-byo-telephony-provider.md).

### Telnyx dial-in phone recording

Auto-configure normally completes dial-in recording with no environment edit: Herald stores the chosen or purchased DID encrypted in church settings, `/audio` displays it, and the TeXML application is already bound. `HERALD_DIALIN_NUMBER` is now only an explicit operator override; when it is set, auto-configure keeps the legacy behavior of binding that number if it already exists on the Telnyx account.

Manual portal setup remains available for unusual cases: rent or choose a Telnyx DID, create a **TeXML application**, point its **voice URL** at the read-only **TeXML dial-in answer URL** shown in Settings (`{HERALD_BASE_URL}/webhooks/telnyx/voice/record/answer`) with method `POST`, assign the application to the DID, and either set `HERALD_DIALIN_NUMBER` or use the Advanced manual-dial-in field in Settings.

The IVR flow is identical to the Plivo flow: one-time or standing 6-digit codes, record up to 300 seconds, `1` listen, `2` re-record, `3` save with a spoken 3-digit confirmation number.


## BYO Plivo onboarding (legacy installations only)

### Voice caller ID

Choose one path:

- **Plivo DID:** rent a US number in Plivo and use it as caller ID. This normally provides the strongest STIR/SHAKEN attestation (Attestation A) but is not the church's existing number.
- **Verified Caller ID:** verify the church's existing US number through Plivo's OTP flow. This preserves familiarity but generally produces Attestation B. Use conservative CPS pacing and watch spam/answer performance.

Store credentials only through the application settings UI; they are encrypted at rest. Never place live Plivo credentials in git or documentation.

### Dial-in phone recording (optional)

To let administrators record blast audio by phone:

1. Rent or choose a Plivo DID in the church's own Plivo account.
2. Set `HERALD_DIALIN_NUMBER` to that number (E.164 or display format — it is only ever shown in the UI).
3. In the Plivo console, point the DID's **answer URL** at `{HERALD_BASE_URL}/webhooks/plivo/voice/record/answer` with method `POST`.
4. Restart Herald. The "Record by phone" card appears in the Audio Library; leaving `HERALD_DIALIN_NUMBER` unset keeps it hidden.

Each session PIN is a one-time 6-digit code valid for `HERALD_DIALIN_PIN_TTL_MINUTES` (default 15, maximum 60). Recordings are limited to 300 seconds and normalized exactly like uploads.

For Georg-hosted instances using the shared dial-in number, the operator instead sets `HERALD_DIALIN_ROUTER_URL` and `HERALD_DIALIN_ROUTER_SECRET` (provisioned per-deployment by the operator); the church does not need its own DID for this feature in that mode. Self-hosters never need these variables.

#### Guest and ministry recording inbox (optional)

Once dial-in recording is configured, an administrator can open **Audio → Guest & Ministry Recording** and enable a rotatable standing 6-digit church recording code. Callers dial the same number, enter that code, record/review/save through the normal phone menu, and hear a 3-digit confirmation number digit-by-digit. Their recording does **not** enter the blast audio library directly. It lands in **Pending Recordings (Inbox)**, where a sender or administrator previews it, edits the title if needed, and chooses **Approve to Library** or **Discard**.

The same section provides two web-based bearer-link flows:

- **Standing unlisted drop-box link** (`/drop/{token}`): optional, admin-enabled, and rotatable. It supports browser recording or audio-file upload with optional name/note fields, plus an on-demand 15-minute phone PIN when dial-in is configured.
- **One-off request links** (`/record/{token}`): created by a sender/administrator with optional pre-filled title and speaker name and a 24/48/72 hour lifetime. They are single-use and revocable.

Copy each plaintext code or URL immediately from the one-time flash. Herald stores only keyed HMAC hashes, so the plaintext cannot be recovered later; rotate the code/link if it is lost or exposed. Pending submissions never become blastable unless approved. Guardrails are configured with:

```bash
# HERALD_INBOX_MAX_PENDING=20       # maximum simultaneous pending items, 1-100
# HERALD_INBOX_MAX_PER_HOUR=10      # durable trailing-hour submission cap, 1-100
# HERALD_INBOX_RETENTION_DAYS=7     # pending-item lifetime before purge, 1-30
```

When the pending cap or hourly cap is reached, web submission returns HTTP `429` and phone callers hear a polite message before hangup. Herald's startup/hourly purge deletes expired pending MP3s. Include `data/audio/inbox` in normal data-directory backups until items are approved, discarded, or expired.

### US SMS A2P 10DLC checklist

Before production US SMS sending:

1. Create or confirm the Plivo brand details match the church/legal entity.
2. Register an appropriate campaign use case.
3. Link the sending number or number pool to the campaign.
4. Confirm opt-in language and recipient consent records.
5. Confirm `STOP`/`UNSTOP` handling is active.
6. Wait for carrier approval and verify Herald reports 10DLC readiness before enabling sends.


## Single Sign-On (OIDC)

Herald supports three identity-provider modes under DEC-003 v2. Local email/password sign-in always remains enabled as the break-glass path. If a bad Georg organization or Platform outage makes entitlements read-only, a local admin with a password can still correct OIDC settings, but cannot use that recovery path to mutate unrelated church, Plivo, caller-ID, or SMS settings.

### Disabled (default)

No OIDC environment variables or Settings UI provider are required. `/healthz` reports `standalone`.

### Georg preset

Use the Georg preset when the church should share the hosted Georg Platform login with Vault and Media. The canonical locked Georg endpoints are the OIDC issuer `https://id.georg.church` and the Platform API `https://api.georg.church`; both are the preset defaults and only need to be set when overriding them. Configure:

- `HERALD_OIDC_PROVIDER=georg`
- `HERALD_OIDC_CLIENT_ID` (or legacy `HERALD_PLATFORM_OIDC_CLIENT_ID`)
- `HERALD_OIDC_CLIENT_SECRET` (or legacy `HERALD_PLATFORM_OIDC_CLIENT_SECRET`)
- `HERALD_PLATFORM_ORG_ID`

Optionally override the canonical endpoints:

- `HERALD_OIDC_ISSUER` (or legacy `HERALD_PLATFORM_OIDC_ISSUER`) — defaults to `https://id.georg.church`
- `HERALD_PLATFORM_API_URL` — defaults to `https://api.georg.church`

Alternatively, an admin can save the same values in **Settings → Sign-In (OIDC) → Single Sign-On (OIDC)**. Georg mode pins the configured organization, maps only recognized Georg roles fail-closed, enforces Herald entitlements, supports RP-Initiated Logout, and makes `/healthz` report `platform`.

### Custom OIDC URL

Use a custom issuer for Google Workspace, Microsoft 365, Pocket ID, or another OIDC provider. Configure:

- `HERALD_OIDC_PROVIDER=custom`
- `HERALD_OIDC_ISSUER=https://issuer.example`
- `HERALD_OIDC_CLIENT_ID=...`
- `HERALD_OIDC_CLIENT_SECRET=...`
- optionally `HERALD_OIDC_ALLOWED_DOMAIN=example.org`

Alternatively, an admin can save the same values in **Settings → Sign-In (OIDC) → Single Sign-On (OIDC)**. At the provider, register the read-only callback URL shown in Settings: `{base_url}/auth/oidc/callback`. Herald uses issuer discovery, Authorization Code + PKCE (S256), cached JWKS verification, single-use state and nonce, and requires `email_verified=true`. If an allowed domain is configured, the verified email must end with that domain.

Custom OIDC users do not become administrators automatically. If the verified email matches an existing local user, Herald preserves that user's existing role; otherwise Herald provisions a fail-closed `viewer` account that an administrator may explicitly promote. Custom mode does not require `HERALD_PLATFORM_ORG_ID` or `HERALD_PLATFORM_API_URL`, and `/healthz` remains `standalone`.

### Precedence and secret handling

Environment variables take precedence over the Settings UI. Setting `HERALD_OIDC_PROVIDER` to any value, including `disabled`, makes OIDC environment-managed. If `HERALD_OIDC_PROVIDER` is absent but the legacy v1 Platform variables are complete, Herald treats them as the Georg preset for backwards compatibility. Otherwise Herald uses the configuration saved in Settings.

Client secrets entered in Settings are encrypted at rest with the deployment `HERALD_SECRET_KEY`; they are write-only in the UI and must never be pasted into tickets, logs, or documentation. Leaving the secret field blank preserves the currently saved secret.

## Availability model and optional idle-shutdown

Georg-hosted Herald is always-on. Self-hosted Herald may optionally use idle-shutdown because it is normally idle, but this is host policy rather than an application default.

Readiness is available in two forms:

```bash
python -m herald.idle_check   # exit 0 = safe to sleep, 1 = busy
curl -fsS http://localhost:8000/healthz
```

A host is safe only when no non-stale blast has `QUEUED`, `DIALING`, `ANSWERED`, or `VOICEMAIL_RESTARTED` recipients. Work older than `HERALD_IDLE_SANITY_TIMEOUT_MINUTES` is reported as wedged but does not hold the host awake forever. `deploy/idle-watchdog.sh`, `deploy/herald-idle-watchdog.service`, and `deploy/herald-idle-watchdog.timer` are reference implementations only: they are off unless the operator deliberately installs them and sets `HERALD_IDLE_SHUTDOWN_COMMAND`.

### On-demand EC2 wake-up (AWS Lambda)

`deploy/lambda-wake/` is an optional companion to the idle watchdog. It lets a small AWS Lambda keep the EC2 host stopped while idle, start it when a visitor or inbound Plivo call arrives, and redirect the request to Herald once `/healthz` returns `200`. This can reduce an always-idle small instance from roughly $20/month to roughly $2–$3/month, depending on instance type and storage.

Pair it with the reference watchdog by configuring the host shutdown command explicitly, for example:

```bash
HERALD_IDLE_SHUTDOWN_COMMAND="systemctl poweroff"
```

Deploy the CloudFormation stack from the wake-kit directory. Replace only the example parameter values; do not commit real IDs, domains, or tokens:

```bash
cd deploy/lambda-wake
aws cloudformation package \
  --template-file template.yaml \
  --s3-bucket REPLACE-WITH-DEPLOYMENT-ARTIFACT-BUCKET \
  --output-template-file packaged-template.yaml
aws cloudformation deploy \
  --template-file packaged-template.yaml \
  --stack-name herald-wake \
  --capabilities CAPABILITY_IAM \
  --parameter-overrides \
    InstanceId=i-EXAMPLE \
    HeraldBaseUrl=https://herald.example.org \
    PlivoAuthToken=replace-with-token-or-omit
```

The package step uploads the local `handler.py` artifact; the generated `packaged-template.yaml` can alternatively be uploaded in the AWS CloudFormation Console with the same parameter values. Do not commit the generated packaged template because it contains account-specific artifact locations. The template creates a Python 3.12 function, a public Lambda Function URL, and a least-privilege role. `ec2:StartInstances` is scoped to the single instance ARN; read-only `ec2:DescribeInstances` requires wildcard resource scope because EC2 does not support instance-scoped describe permissions. Operators creating the function manually can adapt `deploy/lambda-wake/iam-policy.json` and upload a zip containing only `handler.py`.

Runtime configuration is environment-based:

| Variable | Purpose | Default |
|---|---|---|
| `EC2_INSTANCE_ID` | EC2 instance to inspect and start | required |
| `HERALD_BASE_URL` | Public Herald HTTPS base URL, without a trailing slash | required |
| `HERALD_ORIGIN_URL` | Direct EC2 origin HTTPS base URL probed for `/healthz` (avoids the CloudFront `/_georg_wake` failover loop); falls back to `HERALD_BASE_URL` | unset |
| `PLIVO_AUTH_TOKEN` | Optional token enabling fail-closed Plivo V3 signature verification | unset |
| `TELNYX_PUBLIC_KEY` | Optional base64 Telnyx Ed25519 public key enabling fail-closed TeXML webhook verification (requires bundling `cryptography` into the deployment zip; skipped when unavailable) | unset |
| `WAKE_HEALTHZ_TIMEOUT_SECONDS` | `/healthz` probe timeout | `3` |
| `WAKE_PLIVO_WAIT_SECONDS` | Plivo hold interval between wake checks | `20` |

For web access, send users to the Function URL with an optional relative `next` path, for example `?next=/drop/example`. The endpoint refuses absolute or protocol-relative redirect targets. For a BYO Plivo DID, configure the answer URL as the stack's `PlivoAnswerUrl` output (`<function-url>/plivo/answer`) with the `POST` method. For a BYO Telnyx TeXML application, configure the voice URL as the stack's `TelnyxAnswerUrl` output (`<function-url>/telnyx/answer`) with the `POST` method; while booting, callers hear a TeXML `<Say>` hold message with `<Pause>` retries identical in shape to the Plivo flow. While the host boots, the caller hears a short hold message and is redirected through bounded retry attempts; after repeated failures they are asked to hang up and try again later. Note the Lambda Python 3.12 runtime does not include `cryptography`: Telnyx signature verification in Lambda requires bundling that package into the deployment zip, and is skipped (documented in [ADR 0006](../adr/0006-telnyx-byo-telephony-provider.md)) when it is absent — Herald itself always verifies fail-closed.

A stopped EC2 instance does not keep its public IPv4 address. An Elastic IP preserves it but costs about $3.65/month even while stopped at current AWS pricing, partially offsetting the savings. Prefer either a free Cloudflare Tunnel (`cloudflared`) started on boot or the DEC-006 boot-time dynamic DNS update below, then set `HERALD_BASE_URL` to that stable public HTTPS name.

### DEC-006 CloudFront failover and ephemeral-IP origin DNS

The Georg-wide DEC-006 standard removes the idle Elastic IP entirely while giving browsers a zero-JS wake page and keeping Telnyx/Plivo wake webhooks on stable public URLs. It has three cooperating pieces, all shipped in this repository:

1. **CloudFront browser failover** (optional `EnableCloudFront` resources in `deploy/lambda-wake/template.yaml`). When you pass `PublicHostname`, `OriginHostname`, and `AcmCertificateArn` (a us-east-1 ACM certificate covering `PublicHostname`), the stack creates a distribution whose *default* behavior proxies the EC2 origin with the managed `CachingDisabled` cache policy and `AllViewerExceptHostHeader` origin request policy — Caddy on the instance terminates TLS for `OriginHostname`, so the viewer Host header is deliberately not forwarded. `CustomErrorResponses` maps origin `502`/`503`/`504` to `/_georg_wake` with `ResponseCode: 503` and `ErrorCachingMinTTL: 0`: while the instance is stopped or booting, browsers receive the wake page at the exact URL they requested, and its `<meta http-equiv="refresh" content="5">` reloads that same URL until Herald answers — no JavaScript, so a strict Content-Security-Policy is unaffected. Dedicated cache behaviors route `/_georg_wake*` (`GET`/`HEAD`), `/telnyx/answer*`, and `/plivo/answer*` (all methods, including the `POST` the telephony providers use) directly to the wake Lambda Function URL.
2. **The reserved `/_georg_wake` path.** The wake Lambda serves it as a `503` `Cache-Control: no-store` HTML page ("Starting Georg Herald; this takes about a minute."), starting the EC2 instance when it is stopped. `/_georg_wake?status=1` returns the same page with a `200` for manual checks. The existing direct Function URL behavior (`/`, `?next=...`, `?status=1` JSON, `/plivo/answer`, `/telnyx/answer`) is unchanged for backward compatibility.
3. **Ephemeral-IP origin DNS** (`deploy/herald-boot-dns.sh` + `deploy/herald-boot-dns.service`). On every boot the instance reads its current public IPv4 over IMDSv2 and `UPSERT`s a TTL-60 Route 53 `A` record for the origin hostname (for example `origin-herald.example.org`) in the delegated zone — zero per-app NS delegations are required beyond the zone itself. Configure it in `/etc/default/herald-boot-dns`:

```bash
HERALD_ROUTE53_ZONE_ID=Z0123456789ABCDEFGHIJ
HERALD_ORIGIN_HOSTNAME=origin-herald.example.org
```

Install with:

```bash
sudo install -m 0755 deploy/herald-boot-dns.sh /usr/local/sbin/herald-boot-dns
sudo install -m 0644 deploy/herald-boot-dns.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now herald-boot-dns.service
```

On graceful shutdown (including the idle watchdog's `systemctl poweroff`) the unit's `ExecStop` re-runs the script with `--remove`, which parks the record on the unroutable TEST-NET-1 documentation address `192.0.2.1` instead of deleting it: a released ephemeral IPv4 is not left answering for the origin DNS name (and cannot anchor an ACME HTTP-01 validation) while the instance is stopped, while the name keeps resolving so resolvers cannot negative-cache an NXDOMAIN for the zone's SOA minimum (15 minutes by default), which would otherwise delay the first wake after sleep. The parked connection failure drives the normal CloudFront `/_georg_wake` failover. This cleanup is best-effort: ungraceful stops cannot run it, and the residual risk is bounded by CloudFront validating the origin TLS certificate for the origin hostname. The record is republished with the real address on every boot regardless.

The instance IAM role needs only the least-privilege policy in `deploy/boot-dns-iam-policy.json`: `route53:ChangeResourceRecordSets` on the single hosted zone, conditioned with `ForAllValues:StringEquals` on `route53:ChangeResourceRecordSetsNormalizedRecordNames` (the one origin record) and `route53:ChangeResourceRecordSetsRecordTypes` (`A`), plus read-only `route53:GetChange`.

**Critical anti-loop wiring:** when CloudFront fronts `HERALD_BASE_URL`, the Lambda must probe the origin directly or its `/healthz` probe would hit CloudFront, receive the `/_georg_wake` failover page, and never observe readiness. Pass `HeraldOriginUrl=https://origin-herald.example.org` at deploy time (the `HERALD_ORIGIN_URL` environment variable); it falls back to `HERALD_BASE_URL` when unset, so direct Function URL deployments need nothing new. Telnyx/Plivo answer-redirects still point at `HERALD_BASE_URL` — once `/healthz` is `200`, `/telnyx/answer` returns `<Redirect method="POST">` to `{HERALD_BASE_URL}/webhooks/telnyx/voice/record/answer`, which traverses CloudFront's default behavior to the now-live origin, where Herald performs its own fresh Ed25519 signature verification.

**Caddy/Herald split-horizon configuration:** with this layout the instance terminates TLS for the *origin* name while users and webhooks use the *public* name:

```bash
HERALD_DOMAIN=origin-herald.example.org            # Caddy serves this name
HERALD_BASE_URL=https://herald.example.org          # Herald advertises this URL
```

`herald.example.org` DNS points at the CloudFront distribution domain from the `WakeDistributionDomainName` stack output; `origin-herald.example.org` is maintained solely by the boot-DNS publisher.

### Reference idle watchdog

Install on the host (not in the container):

```bash
sudo install -m 0755 deploy/idle-watchdog.sh /usr/local/sbin/herald-idle-watchdog
sudo install -m 0644 deploy/herald-idle-watchdog.service deploy/herald-idle-watchdog.timer /etc/systemd/system/
sudo systemctl daemon-reload
# Edit /etc/systemd/system/herald-idle-watchdog.service first (see below), then:
sudo systemctl enable --now herald-idle-watchdog.timer
```

The watchdog runs one idle check per timer firing (every 5 minutes after a 10-minute post-boot delay) and layers these safety rails:

- **Consecutive idle checks required.** `HERALD_IDLE_REQUIRED_CHECKS` (default 3) consecutive idle results are required before shutdown. The counter persists in `HERALD_IDLE_STATE_FILE` (default `/run/herald-idle-watchdog.count`, a flat file in tmpfs `/run` — deliberately not systemd `RuntimeDirectory`, which is removed every time a oneshot unit deactivates) and resets to zero on any busy check or check error, so a single transient gap between blasts never triggers premature shutdown.
- **Minimum host uptime.** Shutdown is blocked until the host has been up at least `HERALD_IDLE_MIN_UPTIME_SECONDS` (default 600) per `/proc/uptime`, so a freshly booted host never powers off before an administrator can log in and start a blast.
- **Fail-safe shutdown command.** Nothing is ever powered off unless `HERALD_IDLE_SHUTDOWN_COMMAND` is explicitly set (for example `systemctl poweroff`). Unset, the watchdog only logs idle-safe state.
- **Dry-run validation.** `--dry-run` or `HERALD_IDLE_DRY_RUN=1` logs exactly what would happen without executing the shutdown command. Always validate a new installation this way first:

```bash
sudo HERALD_IDLE_DRY_RUN=1 /usr/local/sbin/herald-idle-watchdog --dry-run
journalctl -u herald-idle-watchdog.service
```

- **Check mechanism.** By default the watchdog runs `docker compose ... exec -T herald python -m herald.idle_check` in `HERALD_COMPOSE_DIR` (default `/opt/georg-herald/deploy`). Alternatively set `HERALD_IDLE_HEALTHZ_URL` (for example `http://127.0.0.1:8000/healthz`, or the public HTTPS URL) to check the HTTP health endpoint instead; the response must contain `"idle_safe": true`. The HTTP form is useful when Docker is not available to the watchdog user or when checking a remote host.

After the shutdown command is invoked once, the counter resets, so the command runs at most once per threshold crossing even if the host stays up.

When SMS is enabled, sleeping does not require an additional webhook queue. Plivo enforces `STOP`/`UNSTOP` carrier-side even while Herald is asleep and rejects blocked outbound SMS at zero cost with `error_code=200`. On startup Herald pulls outbound DND-blocked message metadata since the sender-scoped `last_sms_reconciled_at` watermark (or the configured lookback on first run or sender change), mirrors each blocked recipient for the configured Herald sender into SMS DNC, and atomically advances the watermark. A saved SMS draft is reconciled against its own saved sender even if the configured sender changed after drafting. It repeats this best-effort reconciliation before dispatching an SMS blast; transient sync failures do not block sending because Plivo remains the enforcement layer. Live inbound keyword webhooks and outbound status callbacks with `ErrorCode=200` continue to update DNC immediately when the host is awake. Voice-only blasts are unaffected. A missed `UNSTOP` while asleep may leave a conservative local opt-out until a later live webhook or admin action.

## Backup and restore

> **Documented assumption (untested on live restore).** Verify this procedure in a clean scratch container before relying on it for production disaster recovery.

### External Dependencies & Non-Recreatable Assets

| Asset | Purpose | Location | Owner | Recovery |
|---|---|---|---|---|
| `HERALD_SECRET_KEY` | Fernet/HKDF encryption & signed media URLs | host `.env` + church secret store | church operator | Non-recreatable — losing it makes encrypted Plivo creds & phone fields unreadable |
| SQLite WAL DB (`data/herald.db`) & audio uploads (`data/media/`) | church settings, DNC, blast history, audio | local `./data` volume + backups | church operator | Restore consistent `sqlite3 .backup` + `data/media`, remove stale `-wal`/`-shm`, run `alembic upgrade head` |
| BYO Plivo account & DID / Verified Caller ID / 10DLC campaign | voice MPC & SMS delivery + carrier-side DND | Plivo console | church operator | Re-enter creds in Settings UI & re-point webhooks |
| DNS & Reverse Proxy / TLS (Caddy or Cloudflare Tunnel) | public HTTPS ingress for UI & webhooks | church DNS/host | church operator | Restore DNS `A`/tunnel record so Caddy re-issues ACME certs |
| Optional OIDC IdP (Georg `https://id.georg.church` or custom issuer) | SSO | IdP provider | Georg Platform or church IT | Local break-glass admin remains available during IdP outage |

SQLite uses WAL mode. The safest backup is a consistent SQLite backup while the app is running:

```bash
sqlite3 data/herald.db ".backup 'backups/herald-$(date +%Y%m%d%H%M%S).db'"
```

Also back up `data/media` and the configured `HERALD_SECRET_KEY` in the church's secret store. To restore, stop the container, replace the database and media files, confirm permissions, start the container, and run `alembic upgrade head`.

For a cold offline backup, stopping the container and copying the entire `data` directory is acceptable.

## Local admin break-glass

If all administrators are locked out and OIDC is unavailable or misconfigured, use the always-available local break-glass admin path first. The live break-glass CLI creates or reactivates a local admin:

```bash
docker compose exec herald python -m herald.auth.cli create-admin --email admin@example.org
```

Direct database/Python shell reactivation (updating `users.is_active` and role inside the container) is only a fallback if the CLI is unavailable. Record the incident, reason, operator, and time in the church's operational log.

## Incident notes

- Do not paste raw phone numbers into tickets or logs; use HMAC hashes or provider UUIDs.
- If `HERALD_SECRET_KEY` is rotated, previously encrypted credentials and phone fields must be re-encrypted through a deliberate migration procedure; do not rotate casually.
- Webhook signature failures should fail closed. Check `HERALD_BASE_URL`, reverse-proxy path preservation, and Plivo credentials.
