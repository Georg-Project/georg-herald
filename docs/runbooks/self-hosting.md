# Self-hosting Runbook

## Docker Compose deployment

1. Create a host directory and copy `docker-compose.yml` and `.env.example` into it.
2. Copy `.env.example` to `.env` and set:
   - `HERALD_SECRET_KEY`: a long random value used for encryption and URL signing. Back it up with the database; losing it makes encrypted credentials and phone fields unreadable.
   - `HERALD_BASE_URL`: the public HTTPS URL Plivo can reach, for example `https://herald.example.org`.
   - optionally `HERALD_DATABASE_URL` and `HERALD_DATA_DIR` if not using defaults.
   - optionally `HERALD_IDLE_SANITY_TIMEOUT_MINUTES` (default 120) and `HERALD_SMS_RECONCILE_LOOKBACK_DAYS` (default 30).
3. Start the service:

```bash
docker compose up -d --build
docker compose exec herald alembic upgrade head
```

SQLite and uploaded media are persisted in `./data` through the `./data:/app/data` volume.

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

### Cloudflare Tunnel

Create a tunnel, route `herald.example.org` to `http://localhost:8000`, and run `cloudflared` on the host. Use the public tunnel hostname as `HERALD_BASE_URL`. Keep the tunnel token outside the repository.

## BYO Plivo onboarding

### Voice caller ID

Choose one path:

- **Plivo DID:** rent a US number in Plivo and use it as caller ID. This normally provides the strongest STIR/SHAKEN attestation (Attestation A) but is not the church's existing number.
- **Verified Caller ID:** verify the church's existing US number through Plivo's OTP flow. This preserves familiarity but generally produces Attestation B. Use conservative CPS pacing and watch spam/answer performance.

Store credentials only through the application settings UI once implemented; they are encrypted at rest. Never place live Plivo credentials in git or documentation.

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

Use the Georg preset when the church should share the hosted Georg Platform login with Passwords and Media. Configure:

- `HERALD_OIDC_PROVIDER=georg`
- `HERALD_OIDC_ISSUER` (or legacy `HERALD_PLATFORM_OIDC_ISSUER`)
- `HERALD_OIDC_CLIENT_ID` (or legacy `HERALD_PLATFORM_OIDC_CLIENT_ID`)
- `HERALD_OIDC_CLIENT_SECRET` (or legacy `HERALD_PLATFORM_OIDC_CLIENT_SECRET`)
- `HERALD_PLATFORM_ORG_ID`
- `HERALD_PLATFORM_API_URL`

Alternatively, an admin can save the same values in **Settings → Single Sign-On (OIDC)**. Georg mode pins the configured organization, maps only recognized Georg roles fail-closed, enforces Herald entitlements, supports RP-Initiated Logout, and makes `/healthz` report `platform`.

### Custom OIDC URL

Use a custom issuer for Google Workspace, Microsoft 365, Pocket ID, or another OIDC provider. Configure:

- `HERALD_OIDC_PROVIDER=custom`
- `HERALD_OIDC_ISSUER=https://issuer.example`
- `HERALD_OIDC_CLIENT_ID=...`
- `HERALD_OIDC_CLIENT_SECRET=...`
- optionally `HERALD_OIDC_ALLOWED_DOMAIN=example.org`

Alternatively, an admin can save the same values in **Settings → Single Sign-On (OIDC)**. At the provider, register the read-only callback URL shown in Settings: `{base_url}/auth/oidc/callback`. Herald uses issuer discovery, Authorization Code + PKCE (S256), cached JWKS verification, single-use state and nonce, and requires `email_verified=true`. If an allowed domain is configured, the verified email must end with that domain.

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

When SMS is enabled, sleeping does not require an additional webhook queue. Plivo enforces `STOP`/`UNSTOP` carrier-side even while Herald is asleep and rejects blocked outbound SMS at zero cost with `error_code=200`. On startup Herald pulls outbound DND-blocked message metadata since the sender-scoped `last_sms_reconciled_at` watermark (or the configured lookback on first run or sender change), mirrors each blocked recipient for the configured Herald sender into SMS DNC, and atomically advances the watermark. A saved SMS draft is reconciled against its own saved sender even if the configured sender changed after drafting. It repeats this best-effort reconciliation before dispatching an SMS blast; transient sync failures do not block sending because Plivo remains the enforcement layer. Live inbound keyword webhooks and outbound status callbacks with `ErrorCode=200` continue to update DNC immediately when the host is awake. Voice-only blasts are unaffected. A missed `UNSTOP` while asleep may leave a conservative local opt-out until a later live webhook or admin action.

## Backup and restore

SQLite uses WAL mode. The safest backup is a consistent SQLite backup while the app is running:

```bash
sqlite3 data/herald.db ".backup 'backups/herald-$(date +%Y%m%d%H%M%S).db'"
```

Also back up `data/media` and the configured `HERALD_SECRET_KEY` in the church's secret store. To restore, stop the container, replace the database and media files, confirm permissions, start the container, and run `alembic upgrade head`.

For a cold offline backup, stopping the container and copying the entire `data` directory is acceptable.

## Local admin break-glass

If all administrators are locked out and OIDC is unavailable or misconfigured, use the always-available local break-glass admin path first. If that is also unavailable, use local operator access to the host. Create or reactivate a local admin through a documented CLI/admin command once implemented. Until that command exists, restore from backup or use a Python shell inside the container to update `users.is_active` and role directly, then rotate credentials. Record the incident, reason, operator, and time in the church's operational log.

## Incident notes

- Do not paste raw phone numbers into tickets or logs; use HMAC hashes or provider UUIDs.
- If `HERALD_SECRET_KEY` is rotated, previously encrypted credentials and phone fields must be re-encrypted through a deliberate migration procedure; do not rotate casually.
- Webhook signature failures should fail closed. Check `HERALD_BASE_URL`, reverse-proxy path preservation, and Plivo credentials.
