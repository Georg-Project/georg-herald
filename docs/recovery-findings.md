# Recovery Findings

Authoritative home for `georg-herald` recovery findings (`LT-*`) and
irreversible-commitment pre-gates. IDs are stable: never reuse a retired ID;
update status in place and record closure evidence when resolved.

This is a public `AGPL-3.0-only` repository: zero private operational values
appear here — no AWS account IDs, EC2 instance IDs, Elastic IPs, security
group IDs, IAM usernames, SSH key paths, phone numbers, or secrets.

**Private operational storage pointer:** `TBD` — target: St. Paul's **Georg
Vault** once live. It will hold host/network/IAM references, the SSH/SSM
recovery procedure, and `HERALD_SECRET_KEY` backup confirmation.

> **A private pointer alone does not prove recoverability.** Once Georg Vault
> is live, an authorized successor must independently verify they can resolve
> the reference before any finding below can close.

## Recovery Findings

| ID | Summary | Impact | Owner | Status | Safe verification criteria | Closure evidence |
|----|---------|--------|-------|--------|----------------------------|------------------|
| LT-1 | Offline backup of `HERALD_SECRET_KEY` and non-VM SSH/SSM host recovery procedure | Loss of key or host access makes encrypted Plivo credentials, OIDC client secrets, and recipient phone fields unrecoverable | Xan + Georg Herald Architect | open / held — target St. Paul's Georg Vault | Non-destructive presence check of the backup in Vault plus a successor resolution test (an authorized successor independently resolves the reference) | Pending |
| LT-2 | Off-host sync of nightly `sqlite3 .backup` output + `data/media` and clean-container restore rehearsal | On-host-only backups are lost with the host; untested restore may fail when needed | Georg Herald Architect + Xan | open / held — target St. Paul's Georg Vault | Synthetic non-production restore rehearsal in a clean container passing `alembic upgrade head` and `/healthz` | Pending |

## Irreversible / Costly-to-Reverse Commitments

Each commitment below requires a pre-commitment gate: confirm decider, point
of no return, prerequisites, alternatives, recovery limits, and required
approvals **before** executing.

| Commitment | Decider | Point of no return | Prerequisites | Recovery limits | Required approvals |
|------------|---------|--------------------|---------------|-----------------|--------------------|
| `HERALD_SECRET_KEY` generation / rotation (encrypts Plivo creds, OIDC client secrets, recipient phone fields) | Xan | First production data encrypted with the key; rotation discarding the old key | Offline backup custody established (see LT-1) | Without the key, all encrypted at-rest data is unrecoverable | Xan |
| Plivo A2P 10DLC brand / campaign / EIN registration & DID linkage | Xan | Brand/campaign submission to carriers with parish legal identity | Verified parish legal name/EIN; accurate use-case description and sample messages | Re-registration or campaign re-review can take days–weeks; DID re-linkage interrupts SMS sending | Xan |
| Public Plivo webhook URL paths (`/webhooks/plivo/sms/inbound`, `/webhooks/plivo/voice/...`) | Georg Herald Architect | Inbound SMS/voice traffic depending on published paths; paths referenced in the Plivo console | Stable public URL design behind `HERALD_BASE_URL` | Changing paths requires coordinated Plivo console update; inbound STOP/UNSTOP latency gaps in between | Xan |
| Alembic schema migrations on production SQLite WAL DB | Georg Herald Architect | Non-reversible migration applied to production data | Verified on-host backup plus documented restore path; rehearsal on a copy | Down-migrations are not guaranteed; restore-from-backup is the recovery path | Xan |
