# ADR 0005: Guest and standing recording submissions

## Status

Accepted — 2026-12-29

**Provenance:** `owner-approved` — Project owner (Xan), 2026-12-29. Durable source: implementation worker brief for ADR 0005, 2026-12-29.

## Context

Ministry leaders who need to record a church announcement often have no Herald account and may not be able to use a computer or microphone. A blind ministry leader, for example, must be able to call from any phone, record a message, and receive a simple confirmation number while an authorized church user later reviews and sends it. Secretary-initiated invitations also need to work for occasional contributors who should never receive accounts.

ADR 0004 added authenticated one-time dial-in recording sessions that save directly to the audio library. That behavior is correct for trusted administrators but unsafe for unauthenticated contributors: unreviewed guest audio must never become attachable to a blast. Herald therefore needs a moderated inbox, low-friction guest web links, reusable-but-rotatable church access methods, and abuse guardrails while preserving standalone-first operation with zero external services.

## Decision

Herald implements guest and standing recording submissions in this repository as an additive layer over the ADR 0004 audio and IVR pipeline.

### Pending Recordings inbox and blast isolation

Unauthenticated browser and guest-phone submissions create `recording_submissions` rows in `PENDING` state. Their normalized MP3 files live under `data/audio/inbox/{submission_id}.mp3`, separate from permanent library audio. They are never represented as `AudioAsset` rows and therefore cannot be selected or attached to any blast while pending.

Every submission receives a random 3-digit confirmation/reference code rendered as `#XXX` in the moderator inbox. On phone save, Herald speaks the code digit-by-digit (for example, “4, 8, 2”) before hanging up. Signed preview URLs use a distinct `inbox-media:` HMAC domain and only serve `PENDING` inbox files.

A sender or administrator with write entitlement can edit the title, **Approve to Library**, or **Discard** from `/audio`. Approval copies the already-normalized MP3 into the normal audio library, creates the permanent `AudioAsset`, links it back to the submission, removes the inbox file, and records reviewer and review time. Discard removes the inbox file without creating an asset. Viewers receive `403` on both actions.

### Standing church recording code

An administrator can enable, rotate, or disable a 6-digit standing church recording code when `HERALD_DIALIN_NUMBER` is configured. Rotation immediately retires the prior code and, in shared-router mode, deletes the prior router registration after the replacement registration succeeds. Disable deletes the router registration and clears the local hash. The plaintext code is shown once in the admin flash; Herald persists only an HMAC-SHA256 hash with the `standing-pin:` domain separator.

In standalone BYO DID mode, `/webhooks/plivo/voice/record/verify-pin` first checks one-time ADR 0004 PIN sessions and then falls back to the standing-code hash. A matching standing code spawns an inbox-bound internal dial-in session and uses the same record/preview/re-record/save IVR as authenticated phone recording.

### Standing unlisted drop-box link

An administrator can enable, rotate, or disable an unlisted `/drop/{token}` page. The plaintext URL is shown once; only an HMAC-SHA256 hash with the `dropbox-token:` domain separator is persisted. The page requires no login and offers optional name and note fields, browser recording, audio-file upload, and — when `HERALD_DIALIN_NUMBER` is configured — an on-demand one-time phone PIN valid for the normal PIN TTL (default 15 minutes). Rotation immediately invalidates the old link.

### One-off request links

A sender or administrator can create a single-use `/record/{token}` invitation with optional pre-filled title and speaker name and a 24-, 48-, or 72-hour TTL. The plaintext URL is shown once; only an HMAC-SHA256 hash with the `req-token:` domain separator is persisted. Links can be revoked before use, expire automatically, and accept browser recording/upload plus the same optional on-demand phone PIN flow. A successful web or phone submission marks the request `SUBMITTED`; subsequent page access returns `404`. Submission creation revalidates the request state so a completed or revoked request cannot mint additional inbox items through previously started phone sessions.

### Router v1.1 additive seam

The ADR 0004 router client is extended additively, without changing one-time session behavior:

- `DialInRouterClient.register(..., standing: bool = False)` accepts the optional standing flag.
- When `standing=True`, the registration payload includes `"standing": true` and `"ttl_seconds": None`; the target URL is Herald's `/webhooks/plivo/voice/record/standing-enter` with a stateless `standing_token` query parameter derived with the `standing-entry:` HMAC domain.
- Rotate and disable issue best-effort `DELETE /v1/sessions/{session_id}` calls for standing registrations. Rotation deletes the old registration only after the replacement has registered successfully.

The shared-router standing webhook requires `standing_token`, `channel_id`, `call_uuid`, `ts`, and `router_sig`. Herald verifies that `router_sig = HMAC-SHA256(router_secret, "{channel_id}:{call_uuid}:{ts}")` with no more than 60 seconds of clock skew, that both `channel_id` and the standing token match the currently enabled church standing registration, and that standing phone entry remains enabled. It then spawns the same inbox-bound dial-in session used by the standalone fallback. Subsequent recording turns remain bound by the ADR 0004 `step_token` chain.

### Guest page privacy and form validation

`GET /drop/{token}` and `GET /record/{token}` return `Cache-Control: no-store` and `Referrer-Policy: no-referrer`. They render only the submission form and optional phone-code control: no existing audio, blast, recipient, or settings data is exposed. POSTs require a stateless HMAC form token bound to the link class and stored token hash. Invalid or retired tokens return indistinguishable `404` responses.

### Guardrails and retention

Guest submission processing uses the existing `AudioService` validation/transcoding pipeline: 20 MB maximum, any ffmpeg-decodable audio or video container (format detected from magic bytes, not the filename extension), 16 kHz mono MP3, leading/trailing silence trimming (0.2 s padding preserved), and `loudnorm` normalization.

Three durable guardrails are configurable:

- `HERALD_INBOX_MAX_PENDING` (default 20, bounds 1–100): maximum simultaneous `PENDING` submissions. Web overflow returns HTTP `429`; phone callers hear a polite explanation followed by `<Hangup/>`.
- `HERALD_INBOX_MAX_PER_HOUR` (default 10, bounds 1–100): maximum submissions created in the trailing hour. Counts are database-backed and survive restarts. Web overflow also returns HTTP `429` and phone callers hear the same polite hangup.
- `HERALD_INBOX_RETENTION_DAYS` (default 7, bounds 1–30): age after which pending submissions expire. The existing startup/hourly purge marks them `EXPIRED` and deletes their MP3 files.

## Minor observable choices

Within delegated authority, Herald uses these observable defaults:

- Reference codes are 3 digits and are not unique across all history; live pending duplicates are avoided when allocating.
- Guest file input and browser recording accept the same set of formats as authenticated uploads: any ffmpeg-decodable audio or video file. ffmpeg is hardened with `-protocol_whitelist file` (blocking network access and playlist/concat indirection) and `-vn -sn -dn` (audio stream only), and zero-duration or undecodable output is rejected.
- Browser phone-PIN controls appear only when `HERALD_DIALIN_NUMBER` is configured, matching the visibility rule of authenticated phone recording.
- Guest pages use the same server-rendered visual shell as Herald but render no authenticated navigation because `user` is absent.
- Drop-box and request POST responses render confirmation pages rather than redirecting, preserving the unauthenticated flow without storing plaintext tokens in redirect targets.
- A request link’s title and speaker name remain editable by the guest before submission.

## Alternatives considered

1. **Create ordinary user accounts for ministry leaders.** Rejected: account provisioning and password/SSO friction defeat the phone-first accessibility goal and expand credential-management risk.
2. **Save guest recordings directly as `AudioAsset` rows with a boolean review flag.** Rejected: blast composition already trusts `AudioAsset` IDs, so a flag would create a high-risk authorization coupling. Separate inbox storage makes unapproved audio structurally unavailable to blasts.
3. **Use only one-off links.** Rejected: a blind or phone-only ministry leader cannot receive or open a fresh link without help on every occasion; the standing code supports repeatable self-initiated use while remaining rotatable.
4. **Use only a standing drop-box.** Rejected: a long-lived bearer URL is inappropriate for every occasional contributor; one-off TTL links reduce exposure and support revocation.
5. **Store reversible encrypted tokens.** Rejected: tokens need exact-match lookup only. Domain-separated HMAC hashes avoid plaintext recovery from database or backups while preserving rotation semantics.
6. **Extend the router contract incompatibly.** Rejected: hosted and self-hosted Heralds may roll independently. The v1. `standing` field and `ttl_seconds=None` are additive, and one-time sessions keep the ADR 0004 contract unchanged.

## Consequences

- Administrators can offer low-barrier guest recording without creating accounts or weakening blast authorization.
- Anyone possessing an enabled standing code or live link can consume inbox capacity within the configured caps; rotation/disable is the mitigation for compromise.
- HMAC values, signed media URLs, and standing-entry tokens become invalid if `HERALD_SECRET_KEY` is rotated; this is consistent with the existing secret-key recovery boundary.
- The private shared router must implement the additive v1.1 standing registration semantics for shared standing-code operation. Standalone mode remains fully functional without it.
- Inbox files and metadata are local church data and must be included in data-directory backups. Approved audio becomes part of the normal audio-library backup surface.
