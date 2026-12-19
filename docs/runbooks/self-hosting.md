# Self-hosting Runbook

## Docker Compose deployment

1. Create a host directory and copy `docker-compose.yml` and `.env.example` into it.
2. Copy `.env.example` to `.env` and set:
   - `HERALD_SECRET_KEY`: a long random value used for encryption and URL signing. Back it up with the database; losing it makes encrypted credentials and phone fields unreadable.
   - `HERALD_BASE_URL`: the public HTTPS URL Plivo can reach, for example `https://herald.example.org`.
   - optionally `HERALD_DATABASE_URL` and `HERALD_DATA_DIR` if not using defaults.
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

## Backup and restore

SQLite uses WAL mode. The safest backup is a consistent SQLite backup while the app is running:

```bash
sqlite3 data/herald.db ".backup 'backups/herald-$(date +%Y%m%d%H%M%S).db'"
```

Also back up `data/media` and the configured `HERALD_SECRET_KEY` in the church's secret store. To restore, stop the container, replace the database and media files, confirm permissions, start the container, and run `alembic upgrade head`.

For a cold offline backup, stopping the container and copying the entire `data` directory is acceptable.

## Local admin break-glass

If all administrators are locked out and Platform OIDC is unavailable or misconfigured, use local operator access to the host. Create or reactivate a local admin through a documented CLI/admin command once implemented. Until that command exists, restore from backup or use a Python shell inside the container to update `users.is_active` and role directly, then rotate credentials. Record the incident, reason, operator, and time in the church's operational log.

## Incident notes

- Do not paste raw phone numbers into tickets or logs; use HMAC hashes or provider UUIDs.
- If `HERALD_SECRET_KEY` is rotated, previously encrypted credentials and phone fields must be re-encrypted through a deliberate migration procedure; do not rotate casually.
- Webhook signature failures should fail closed. Check `HERALD_BASE_URL`, reverse-proxy path preservation, and Plivo credentials.
