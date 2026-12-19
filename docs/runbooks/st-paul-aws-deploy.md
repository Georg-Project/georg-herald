# Runbook: St. Paul standalone Herald on always-on AWS

Deploy a standalone, BYO-Plivo Herald instance for St. Paul Austin on an
**always-on** AWS host. This host is intentionally separate from Georg Media's
idle-watchdog host: inbound Plivo `STOP`/`UNSTOP` SMS and voice webhooks must
stay reachable 24/7, so Herald must never be idled or hibernated.

## 1. Provision the host

Either service works; Lightsail is simplest for a single-parish deployment.

| | EC2 | Lightsail |
|---|---|---|
| Size | `t3.small` (2 GB RAM) | 2 GB / 2 vCPU bundle |
| OS | Ubuntu 24.04 LTS | Ubuntu 24.04 LTS |
| Disk | 20 GB gp3 | included |

**Security group / firewall: open ports 80 and 443 only** (plus SSH 22
restricted to operator IPs). No other inbound ports — Caddy is the sole
ingress; the Herald container is bound to the Compose internal network only.

Allocate a static IP (EC2 Elastic IP or Lightsail static IP) and attach it.

## 2. DNS

Create an `A` record pointing `herald.stpaulaustin.org` at the static IP.
Caddy cannot complete the Let's Encrypt challenge until DNS resolves, so do
this before first launch.

## 3. Install Docker

```bash
curl -fsSL https://get.docker.com | sh
sudo usermod -aG docker $USER   # re-login afterwards
```

## 4. Configure and launch

```bash
git clone https://github.com/Georg-Project/georg-herald.git
cd georg-herald/deploy
cp .env.prod.example .env.prod
$EDITOR .env.prod
```

Required edits in `.env.prod`:

- `HERALD_DOMAIN=herald.stpaulaustin.org`
- `HERALD_BASE_URL=https://herald.stpaulaustin.org`
- `HERALD_SECRET_KEY` — generate with `openssl rand -base64 48`. **Back this
  value up offline.** If it is lost, encrypted Plivo credentials and phone
  numbers in the database become unrecoverable.
- Leave every `HERALD_PLATFORM_*` variable commented out for standalone
  operation.

Launch (note `--env-file`: Compose only reads `.env` for variable substitution
by default, so the file must be passed explicitly or `HERALD_DOMAIN` will be
empty and TLS issuance will fail):

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d
docker compose --env-file .env.prod -f docker-compose.prod.yml logs -f   # verify TLS issuance
```

Verify `https://herald.stpaulaustin.org/healthz` returns
`{"status":"ok", ... "mode":"standalone"}`.

## 5. Bootstrap the first admin (break-glass CLI)

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml exec herald \
  python -m herald.auth.cli create-admin --email office@stpaulaustin.org
```

Choose a password of at least 12 characters at the prompt. This local admin
works even if Georg Platform is unreachable and is the DEC-002 §7 recovery
path — keep the credentials in the parish password safe.

## 6. Configure BYO Plivo

In the Herald admin UI:

1. Enter the parish's own Plivo `auth_id` / `auth_token` (stored encrypted
   with `HERALD_SECRET_KEY`).
2. Caller ID: either a **Plivo DID** purchased on the parish account, or the
   parish office number as a **Verified Caller ID** — Plivo sends an OTP to
   that number during verification; enter it in the Plivo console first, then
   select the attested number in Herald.
3. SMS sender number: use the Plivo DID.

## 7. Point Plivo webhooks at Herald

In the Plivo console, for the DID/application:

- Inbound SMS webhook: `https://herald.stpaulaustin.org/webhooks/plivo/sms`
  — required so `STOP`/`UNSTOP` replies reach the DNC service at any hour.
- Voice answer/hangup webhooks:
  `https://herald.stpaulaustin.org/webhooks/plivo/voice/...` as shown in the
  Herald admin UI.

This is the reason the host must be always-on: a missed inbound `STOP` is a
compliance failure.

## 8. A2P 10DLC readiness checklist

US application-to-person SMS on 10-digit long codes requires registration:

- [ ] Plivo account has a completed 10DLC **brand** registration (parish legal
      name, EIN).
- [ ] 10DLC **campaign** registered with accurate use-case description
      ("church member notifications") and sample messages including opt-out
      language ("Reply STOP to unsubscribe").
- [ ] Plivo DID linked to the registered campaign.
- [ ] Herald settings show `sms_10dlc_status = verified` before the first SMS
      blast.
- [ ] Voice-only blasts do not require 10DLC, but SMS blasts must not be sent
      until registration is approved — carriers filter unregistered traffic.

## 9. SQLite backup and restore

Herald keeps everything in `./data` (SQLite WAL database plus uploaded audio).
Nightly cron on the host:

```cron
0 3 * * * cd /home/ubuntu/georg-herald/deploy && mkdir -p data/backups && sqlite3 data/herald.db ".backup 'data/backups/herald-$(date +\%Y\%m\%d).db'" && ls -1t data/backups/herald-*.db | tail -n +15 | xargs -r rm
```

Use `sqlite3 .backup` (not a raw file copy) so the snapshot is consistent with
WAL. Copy backups off-host weekly (e.g. `scp` or S3 sync).

Restore: stop the stack, replace `data/herald.db` with the backup, remove any
stale `herald.db-wal`/`herald.db-shm`, and `docker compose --env-file .env.prod -f docker-compose.prod.yml up -d`.

## 10. Operations notes

- Updates: `git pull`, then `docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build`.
- Logs: `docker compose --env-file .env.prod -f docker-compose.prod.yml logs herald` — Herald never
  logs raw phone numbers, credentials, or webhook secrets.
- Platform outage: nothing changes — this deployment is standalone; local
  admin sign-in is unaffected.
