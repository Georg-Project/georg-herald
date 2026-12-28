# ADR 0004: Dial-in phone recording and shared-router seam

## Status

Accepted — 2026-12-28

**Provenance:** `owner-approved` — Project owner (Xan), 2026-12-28. Durable source: `Georg-Project/georg-architecture` `DEC-005` (`v3`).

## Context

`DEC-005 v3` requires Herald to offer "Record by phone": a parish administrator starts a recording session in the web UI, receives a short numeric code, calls a phone number, enters the code, records a message, reviews it, re-records or saves — without a computer or microphone. The recording becomes a normal `AudioAsset` usable in voice blasts.

Two deployment shapes must be supported:

1. **Standalone BYO Plivo DID**: a self-hosting church points its own Plivo number's answer URL at Herald. No Georg infrastructure is involved.
2. **Hosted shared router**: many hosted Herald instances share one dial-in DID operated by Georg. A tiny router answers the shared DID, collects the PIN, and redirects the call to the correct Herald instance.

Because Herald is public `AGPL-3.0-only` and standalone-first (ADR 0003), the full IVR must live in this repository. The shared router carries zero audio and zero church data: it only maps a PIN to a target webhook URL for the session TTL, so it can remain a small private operational service without embedding product logic.

## Decision

Herald implements the complete dial-in IVR itself, in both modes, gated behind `HERALD_DIALIN_NUMBER` (when unset the feature is fully hidden and inert).

### IVR flow

1. `POST /audio/dial-in/start` creates a `dialin_recording_sessions` row with a 6-digit PIN (`000000`–`999999`), retrying up to 3 times on local or router `409` collision. Only `pin_hash` — HMAC-SHA256 over `"dialin-pin:" + pin` keyed by `HERALD_SECRET_KEY` — is persisted; the plaintext PIN is shown exactly once in the UI flash and is never re-read from the database.
2. The caller dials the number, enters the PIN, hears a beep, and records (max `300` seconds, `finishOnKey=#`).
3. After capture, Herald downloads the recording and transcodes it through the existing `AudioService` ffmpeg pipeline (16 kHz mono MP3 + `loudnorm`) into `data/audio/pending/{session_id}.mp3`.
4. A one-digit menu follows: `1` listen again, `2` re-record (pending file discarded), `3` save. Saving promotes the pending file into a permanent `AudioAsset` with `source=recording`.

### Standalone BYO DID mode (`dialin_number` set, `dialin_router_url` unset)

- The church points its Plivo DID answer URL at `{base_url}/webhooks/plivo/voice/record/answer`.
- Every IVR webhook verifies `X-Plivo-Signature-V3` with the church's own BYO Plivo auth token, exactly like the existing MPC/SMS webhooks.
- After the first PIN verification binds the session to the call's `CallUUID`, every subsequent turn (`captured`, `menu`) additionally requires a `step_token`: an HMAC-SHA256 over `step:{session_id}:{call_uuid}:{expires_at_epoch}` keyed by `HERALD_SECRET_KEY`, carried in the action URL query string.
- Failed PIN attempts are tracked per `CallUUID` in memory (never persisted); 3 invalid attempts end the call.

### Shared-router mode (`HERALD_DIALIN_ROUTER_URL` + `HERALD_DIALIN_ROUTER_SECRET` set)

Router v1 API contract (implemented Herald-side only; the router itself is a private operational service outside this repository):

- `POST /v1/register` — body `{session_id, pin, target_url, ttl_seconds}`, header `Authorization: Bearer <router_secret>`. Returns `409` when the PIN is already active, triggering client-side retry with a fresh PIN.
- `DELETE /v1/sessions/{session_id}` — best-effort invalidation when a session is saved or cancelled. Audio save never fails because the router is transiently unreachable.
- Redirect: the router answers the shared DID, collects the PIN with `<GetDigits>`, and `<Redirect>`s the call to the registered `target_url`. Herald registers `target_url` as `{base_url}/webhooks/plivo/voice/record/enter?session_id=...&entry_token=...` — the entry token therefore reaches the router opaquely inside the URL it stores for the session TTL — and the router appends its own `ts` and `router_sig` redirect parameters.

Herald's `/enter` webhook verifies, in order:

- `entry_token`: HMAC-signed, session-bound token minted at session creation with the same TTL as the PIN (`HERALD_DIALIN_PIN_TTL_MINUTES`), so it can never expire before the PIN it accompanies. Herald verifies it statelessly.
- `router_sig = HMAC-SHA256(router_secret, "{session_id}:{call_uuid}:{ts}")` with `|now - ts| <= 60` seconds.
- The session is `PENDING` and unexpired; the first valid entry binds `call_uuid`. Any replay of the same entry or a second `CallUUID` is rejected with `403` because the session is no longer `PENDING`.
- Subsequent turns use the same `CallUUID`-bound `step_token` as standalone mode. Because the shared DID belongs to the operator's Plivo account (not the church's), `X-Plivo-Signature-V3` cannot be verified with the church's BYO token in this mode; the step-token chain is the integrity boundary.

### SSRF protection on `RecordUrl`

`RecordUrl` is attacker-influenced input (a hostile party controlling an answer URL response could point it anywhere). Downloads are restricted to `https://` URLs whose hostname is in an explicit allowlist: `media.plivo.com`, `api.plivo.com`, or `s3.amazonaws.com` with a path starting with `/recordings_`. Redirects are never followed, and downloaded bytes are capped at `AudioService.max_bytes` (20 MB).

### Minor observable choices (spec-gap record, per Charter v1.4.0)

- Max recording length: `300` seconds (`maxLength` on `<Record>`).
- PIN length: 6 digits, displayed as `XXX-XXX` in the flash message.
- PIN TTL: `HERALD_DIALIN_PIN_TTL_MINUTES` (default 15, bounds 1–60).
- XML success responses return HTTP `200` with `application/xml`; all verification failures return `403` with an empty body; processing failures (bad/missing recording) return `422`.
- `s3.amazonaws.com` is allowlisted only for the `/recordings_` path prefix because Plivo serves some recordings from its own S3 bucket.
- Failed PIN attempt counting is in-memory per `CallUUID`; a process restart resets the counter, which fails open by at most 3 extra attempts per call and never grants access without a valid PIN.

## Alternatives considered

- **Hosted-only IVR implemented inside Georg Platform** — rejected: self-hosters would lose "Record by phone" entirely, violating standalone-first (ADR 0003) and `DEC-005 v3`'s requirement that the feature work in BYO mode.
- **Embedding the shared router inside the `georg-platform` identity/entitlements API** — rejected: it would couple a telephony call-path component (latency- and uptime-critical, Plivo-facing) to the identity plane, and would force product audio flow logic into the private platform. A tiny standalone router with a two-endpoint v1 contract keeps the blast radius minimal and carries zero audio or church data.
- **Storing PINs encrypted-at-rest instead of hashed** — rejected: there is no legitimate need to recover a plaintext PIN after the one-time flash; HMAC hashing with a domain separator is strictly safer and matches the existing phone-hash privacy pattern.

## Consequences

- Self-hosters get the full feature with one Plivo DID and one environment variable; no Georg services are required.
- The hosted shared router can be built, operated, and rotated independently; Herald only depends on the v1 contract above.
- PINs, entry tokens, step tokens, and pending-preview URLs are all HMAC-bound to `HERALD_SECRET_KEY`; rotating that key invalidates in-flight sessions (acceptable: sessions are at most 60 minutes, 15 by default).
- Pending recordings are short-lived files under `data/audio/pending/`; the hourly purge loop expires stale sessions and deletes leftovers, so abandoned recordings cannot accumulate.
- Nothing in this feature stores or logs raw phone numbers; the IVR never needs the caller's number.
