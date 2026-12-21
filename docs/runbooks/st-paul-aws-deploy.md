# Runbook: St. Paul standalone Herald on AWS

Deploy a standalone, BYO-Plivo Herald instance for St. Paul Austin on AWS.
Georg-hosted Herald is always-on, while this standalone host may remain always-on
or optionally use self-hosted idle-shutdown. Idle-shutdown is safe for SMS consent
state because Plivo enforces `STOP`/`UNSTOP` carrier-side while Herald sleeps;
Herald mirrors the resulting zero-cost `error_code=200` blocks at startup and
again immediately before dispatching an SMS blast.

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

If DNS is managed in Cloudflare, set the `A` record to **DNS only (grey cloud /
Proxy OFF)** so Caddy can complete Let's Encrypt ACME directly and Plivo
webhooks are not interfered with by the Cloudflare proxy/WAF.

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

- Inbound SMS webhook: `https://herald.stpaulaustin.org/webhooks/plivo/sms/inbound`
  — required so `STOP`/`UNSTOP` replies reach the DNC service at any hour.
- Voice answer/hangup webhooks:
  `https://herald.stpaulaustin.org/webhooks/plivo/voice/...` as shown in the
  Herald admin UI.

Live webhooks remain the lowest-latency path. If the host sleeps, Plivo still
blocks stopped recipients carrier-side; Herald reconciles the resulting
`error_code=200` metadata before further SMS sends. Reconciliation is
best-effort and does not block dispatch because Plivo remains the enforcement layer.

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

**Tested vs. assumed:** the nightly on-host `sqlite3 .backup` cron is
configured. Off-host backup sync and full restore are **documented assumptions
(untested)** and are currently **open/held** pending St. Paul's **Georg Vault**
going live — see §12 below.

Restore: stop the stack, replace `data/herald.db` with the backup, remove any
stale `herald.db-wal`/`herald.db-shm`, and `docker compose --env-file .env.prod -f docker-compose.prod.yml up -d`.

## 10. Operations notes

- Updates: `git pull`, then `docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --build`.
- Logs: `docker compose --env-file .env.prod -f docker-compose.prod.yml logs herald` — Herald never
  logs raw phone numbers, credentials, or webhook secrets.
- Platform outage: nothing changes — this deployment is standalone; local
  admin sign-in is unaffected.

## 11. Optional idle-shutdown

Always-on operation remains the simplest production choice. If power cost or host policy makes sleep desirable, install the reference watchdog only after choosing the host shutdown mechanism:

```bash
sudo install -m 0755 deploy/idle-watchdog.sh /usr/local/sbin/herald-idle-watchdog
sudo install -m 0644 deploy/herald-idle-watchdog.service deploy/herald-idle-watchdog.timer /etc/systemd/system/
# edit the service to set HERALD_COMPOSE_DIR and HERALD_IDLE_SHUTDOWN_COMMAND
sudo systemctl daemon-reload
```

Before enabling the timer, validate with a dry run — the watchdog logs what it would do without executing anything:

```bash
sudo HERALD_COMPOSE_DIR=/home/ubuntu/georg-herald/deploy \
  HERALD_IDLE_DRY_RUN=1 /usr/local/sbin/herald-idle-watchdog --dry-run
```

The watchdog is hardened against premature shutdown:

- **3 consecutive idle checks** (`HERALD_IDLE_REQUIRED_CHECKS`) are required before shutdown; any busy check or error resets the persisted counter to zero, so a transient gap between blasts cannot trigger shutdown.
- **600 seconds minimum host uptime** (`HERALD_IDLE_MIN_UPTIME_SECONDS`) must elapse first, so a freshly booted host never powers off before you can log in and start a blast.
- The check runs through `docker compose exec herald python -m herald.idle_check` by default; alternatively set `HERALD_IDLE_HEALTHZ_URL=http://127.0.0.1:8000/healthz` to poll the HTTP health endpoint's `"idle_safe": true` field. (On this deployment the container is only on the Compose internal network, so prefer the default docker exec form or expose the port locally first.)
- Nothing is powered off unless `HERALD_IDLE_SHUTDOWN_COMMAND` (for example `systemctl poweroff`) is deliberately set in the service unit.

Then enable:

```bash
sudo systemctl enable --now herald-idle-watchdog.timer
journalctl -u herald-idle-watchdog.service   # inspect check history
```

Do not enable this on Georg-hosted Herald. The default sanity timeout is 120 minutes and can be changed with `HERALD_IDLE_SANITY_TIMEOUT_MINUTES`.

## 12. Private operational inventory & held Loss Test items

This public `AGPL-3.0-only` repository contains **zero private values** — no
AWS account IDs, instance IDs, Elastic IPs, security group IDs, IAM usernames,
SSH key paths, phone numbers, or secrets. Those live only in private
operational storage.

**Private operational storage pointer:** `TBD` — target: St. Paul's **Georg
Vault** once live. It will hold host/network/IAM references, the SSH/SSM
recovery procedure, and `HERALD_SECRET_KEY` backup confirmation. Never commit
those values to this repository. **A private pointer alone does not prove
recoverability** — once Georg Vault is live, an authorized successor must
independently verify they can resolve the reference.

Recovery findings `LT-1` (offline `HERALD_SECRET_KEY` backup + host recovery
procedure) and `LT-2` (off-host backup sync + clean-container restore
rehearsal), along with the irreversible-commitment pre-gates
(`HERALD_SECRET_KEY` rotation, Plivo A2P 10DLC registration, public webhook
paths, production migrations), are tracked authoritatively in
[`../recovery-findings.md`](../recovery-findings.md) — see that file for
status, verification criteria, and closure evidence rather than duplicating
them here.

**Remaining manual checks & owners:**

| Check | Owner | Status |
|-------|-------|--------|
| Live Plivo test voice call (MPC answer/voicemail behavior) | Xan / parish operator | pending — before first live blast |
| A2P 10DLC carrier approval verification (`sms_10dlc_status = verified`) | Xan / parish operator | pending — gates all SMS sending |
| Live Caddy ACME certificate issuance for `herald.stpaulaustin.org` | Xan / parish operator | verify at first launch (step 4) |
| Off-host backup restore rehearsal in clean container | Xan / parish operator | open / held — see `LT-2` in [`../recovery-findings.md`](../recovery-findings.md) |
