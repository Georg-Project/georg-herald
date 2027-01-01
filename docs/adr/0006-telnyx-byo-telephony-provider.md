# ADR 0006: Telnyx as a second BYO telephony provider

## Status

Accepted — 2026-12-30

**Provenance:** `owner-approved` — Project owner (Xan), 2026-12-30. Durable source: implementation worker brief for ADR 0006, 2026-12-30.

## Context

Herald launched with Plivo as its only bring-your-own (BYO) telephony provider (ADR 0001). Churches evaluating Herald increasingly hold Telnyx accounts instead, and Telnyx pricing/verifiability differs enough that supporting both providers materially widens the churches Herald can serve. Telnyx has no multiparty-call primitive equivalent to Plivo's MPC, no carrier-side DND blocklist parity, and a different webhook signing scheme (Ed25519 rather than HMAC), so the integration seams must be decided deliberately rather than bolted on.

## Decision

Herald supports **Telnyx** as a first-class BYO telephony provider alongside Plivo. `church_settings.telephony_provider` selects the active provider per operation through the `LazyTelephonyProvider` facade, so switching providers takes effect without a restart. All existing Plivo code, webhooks, and tests remain intact; inactive-provider credentials stay encrypted but unused.

**Provider default and UI visibility (owner decision — Xan, 2026-12-31):** Telnyx is the **default** provider. New installations and any installation without Plivo credentials already saved default to `"telnyx"`; the `0009` migration preserves `"plivo"` only for existing databases that already have `plivo_auth_id_enc` populated, so existing Plivo installs do not silently break. Plivo is **hidden from the Settings UI** — no provider selector option, no Plivo credential fields — because Plivo gates SMS behind an enterprise tier (~$1,000/month) and churches must not onboard onto a provider they cannot keep once they want SMS. UI submissions cannot switch a non-Plivo installation to Plivo; installations already on Plivo keep their credential management UI and may stay. The Plivo backend (provider, webhooks, tests) remains fully intact behind the `TelephonyProvider` seam for backward compatibility.

### MPC emulation with Call Control conferences

Telnyx Call Control has no MPC resource. Herald emulates the one-participant MPC with per-call named Telnyx conferences:

1. `start_mpc_call` dials through `POST /v2/calls` with `connection_id`, `webhook_url` (the answer URL), and a base64 JSON `client_state` carrying the unique `mpc_name` (`herald-<uuid>`), mirroring the Plivo room-naming scheme so concurrent blasts to the same number never collide.
2. On `call.answered`, the webhook creates a fresh named conference (`beep_enabled="never"`, `comfort_noise=false`) anchoring the answered leg.
3. `conference.participant.joined` starts blast audio playback on the leg.

### Voicemail/greeting restart heuristic — speaking events, NOT AMD

Herald deliberately does **not** use Telnyx answering-machine detection. Instead it reuses Herald's exact existing early-speaking restart heuristic: a `conference.participant.speak.started` event within `mpc_restart_window_seconds` of the participant join triggers `playback_stop` + `playback_start` (audio restart, because a voicemail greeting speaking over the audio means the greeting started early and the message must restart so it is captured after the beep), up to `mpc_max_restarts` per call. The interrupted playback's `call.playback.ended` event is consumed by the restart-in-flight flag, exactly as the Plivo MPC engine does with `ParticipantAudioStop`.

### Webhook security

Telnyx signs webhooks with Ed25519: `telnyx-signature-ed25519` (base64 signature) over `f"{timestamp}|".encode() + body`, with the timestamp in `telnyx-timestamp`. Herald verifies against the church's base64 Telnyx public key (stored Fernet-encrypted in `telnyx_public_key_enc`) with a 300-second replay tolerance and **fails closed** (`403`) on missing, malformed, wrong-key, tampered, or stale signatures. Unlike Plivo's scheme, the URL is not part of the signed payload, so blast/recipient routing identifiers travel as query parameters on `/webhooks/telnyx/voice/events`.

Because Telnyx posts all call events to the single `webhook_url` given at dial time, `/webhooks/telnyx/voice/events` handles both blast calls (`?blast_id=…&recipient_id=…`) and single test calls (`?mode=test&asset_id=…`).

### One-click auto-configuration

`ByoTelnyxProvider.autoconfigure(base_url, dialin_number=…)` idempotently provisions the Telnyx account from the Settings UI. **Saving the Telephony tab automatically runs auto-configuration** — there is no separate button; `POST /settings/telnyx/autoconfigure` remains as the shared endpoint backing the Advanced tab's manual re-run form (admin + CSRF + entitlement-guarded like `/settings`). The setup card deliberately has only two inputs: the Telnyx API key and the church's ordinary US phone number. Phone input is normalized through the shared US-default normalizer, so `(512) 555-0100`, `512-555-0100`, `5125550100`, `15125550100`, and `+15125550100` all become `+15125550100`; US numbers are displayed and prefilled as `XXX-XXX-XXXX` via `format_phone_display`. During auto-configuration Herald also checks `GET /v2/verified_numbers` (`ByoTelnyxProvider.is_number_verified`, failing closed to `False`): a church number already verified on the Telnyx account is marked `VERIFIED_EXTERNAL` immediately, skipping the OTP step. The normalized church number is stored Fernet-encrypted in `ChurchSettings.default_caller_id` immediately as an unverified number (`CallerIdAttestation.UNKNOWN`); ownership is established later through the Verified Numbers OTP flow, which the Settings form pre-fills with the remembered number.

Auto-configuration finds-or-creates by exact name — **outbound voice profile** `Georg Herald Outbound` (`whitelisted_destinations: ["US"]`), **Call Control application** `Georg Herald Voice` (`webhook_event_url` = `{base_url}/webhooks/telnyx/voice/events`, `webhook_api_version` `2`, linked to the outbound profile), and **TeXML application** `Georg Herald Dial-In` (`voice_url` = `{base_url}/telnyx/answer`, which CloudFront routes to the wake Lambda on stop-when-idle installs and Herald also serves directly as an alias to `/webhooks/telnyx/voice/record/answer` on always-on installs so no wake-URL setting is needed) — patching existing same-named resources to the desired state instead of duplicating them. The Call Control application id is saved into `ChurchSettings.telnyx_connection_id` automatically. The webhook public key is fetched automatically from `GET /v2/public_key`; the dedicated **Settings → Advanced** tab remains the manual override for the public key, connection id, manual dial-in number, and explicit manual DID binding (behind a warning banner, since Save auto-configures). Until telephony is configured and the church number verified, a two-step setup funnel gates the app pages (never public/operational endpoints or the OIDC recovery path) so the administrator completes setup before anything else. Inline replacement API/public keys are used in memory first and are not persisted until auto-configuration succeeds, so a rejected or mistyped replacement key cannot overwrite working saved credentials.

After the applications are configured, Herald chooses the dial-in DID without a top-level “number to bind” prompt:

1. If the Telnyx account has no existing phone numbers, Herald searches `GET /v2/available_phone_numbers` in descending proximity to the church number — same NPA-NXX (`national_destination_code` plus a `phone_number[starts_with]` exchange prefix), then same area code with `best_effort`, then any US local number — and purchases the closest result with `POST /v2/number_orders`, passing the TeXML application id as the order's top-level `connection_id` so purchase and binding happen together.
2. If the account already has phone numbers and the admin has not chosen one, Herald does not purchase anything. It re-renders Settings with an inline picker listing those numbers plus a “buy a new local number closest to your church's phone number” choice.
3. Choosing an existing number binds it with `PATCH /v2/phone_numbers/{id}` (`connection_id` = TeXML application id); choosing purchase follows the same proximity search and number-order flow.

The selected or purchased DID is stored Fernet-encrypted in `ChurchSettings.telnyx_dialin_number_enc` (Alembic `0010_telnyx_dialin_number`). `/audio` and guest phone recording use that stored number when `HERALD_DIALIN_NUMBER` is unset, so dial-in recording starts working after auto-configuration without an environment edit. A configured `HERALD_DIALIN_NUMBER` remains an explicit operator override and preserves the manual binding path. Errors are surfaced as friendly flash banners without ever leaking the API key, response bodies, or unmasked phone numbers.

### TeXML dial-in recording IVR

The dial-in recording IVR is re-implemented in TeXML (`<Gather>`, `<Say>`, `<Play>`, `<Record>`, `<Redirect>`, `<Hangup>`) at `/webhooks/telnyx/voice/record/answer`, `/verify-pin`, `/captured`, and `/menu`, wired into the exact same `DialInRecordingService` and `GuestRecordingService` as the Plivo XML flow: one-time PINs, the standing church phone code, 3-attempt lockout, and the `1` listen / `2` re-record / `3` save menu with the spoken 3-digit confirmation number. TeXML posts `CallSid` and `RecordingUrl` form keys instead of Plivo's `CallUUID`/`RecordUrl`. The Telnyx IVR is always direct-to-Herald; the Plivo shared-router mode (ADR 0004) does not apply to it.

### Recording SSRF allowlist

The `RecordUrl`/`RecordingUrl` download allowlist now additionally permits HTTPS URLs on `telnyx.com` and any `*.telnyx.com` subdomain, plus `s3.amazonaws.com` paths beginning `/telnyx` (Telnyx S3 recording buckets). Redirects remain forbidden and the 20 MB cap is unchanged.

### SMS, DND reconciliation, caller-ID verification, 10DLC

- SMS sends through `POST /v2/messages` (honoring the unchanged `HERALD_SMS_ENABLED=false` default).
- Telnyx has no carrier-side DND blocklist equivalent to Plivo's `error_code=200` message filtering, so `list_dnd_blocked_messages` returns an empty list; STOP-keyword inbound handling remains the opt-out mechanism. This is an honest capability gap, not silent omission.
- Caller-ID OTP verification uses the **Telnyx Verified Numbers API** (`POST /v2/verified_numbers`, `POST /v2/verified_numbers/{number}/actions/verify`, `GET /v2/verified_numbers`): an admin enters the church office number in Settings, picks `call` or `sms`, optionally supplies a DTMF `extension` (dialed after connect, supporting church office phone trees), receives Telnyx's verification code, and confirms it in-app — on success Herald saves the number as the default caller ID automatically. The verification id is the phone number itself, URL-quoted with `urllib.parse.quote(..., safe='')` on the verify path. (This supersedes the initial honest-unsupported assessment in this ADR's first version: the Verified Numbers API *does* verify external caller IDs, unlike the Verify API for contacts.)
- 10DLC readiness checks are best-effort: number presence plus messaging-profile linkage. Telnyx brand/campaign depth is not introspected; the check reports `messaging_profile` gaps and otherwise reports `active`.

### `end_mpc` teardown

`end_mpc` hangs up the single conference leg via an in-memory `mpc_name → call_control_id` map recorded at dial time, falling back to a Telnyx conference-name lookup (`GET /v2/conferences?filter[name]=`) plus per-participant leg hangups (`GET /v2/conferences/{id}/participants`) so teardown survives process restarts; Telnyx ends a conference when its last leg disconnects.

### Lambda wake-up kit

`POST /telnyx/answer` (or `?mode=telnyx`) serves TeXML mirroring the Plivo wake flow: `<Redirect>` to `{HERALD_BASE_URL}/webhooks/telnyx/voice/record/answer` when Herald is awake, otherwise `<Say>` + `<Pause>` + retry `<Redirect>` (attempts 1–2) and a polite hangup at attempt 3. Lambda Python 3.12's stdlib has no Ed25519 implementation, so signature verification in Lambda is **optional**: it runs only when `TELNYX_PUBLIC_KEY` is set **and** the `cryptography` package is bundled into the deployment zip; otherwise verification is skipped. This is safe because the wake endpoint carries no secrets and only redirects or pauses — Herald itself always verifies signatures fail-closed with `cryptography` available. Verified webhook security is never weaker at the Herald boundary.

## Consequences

- Churches can run Herald entirely on Telnyx credentials; Telnyx is the default onboarding path while legacy Plivo installations remain supported.
- Provider switching is a Settings change; no restart or migration beyond Alembic `0010_telnyx_dialin_number` is required.
- Inbound SMS webhooks remain Plivo-only in this iteration; Telnyx SMS delivery-status and inbound webhooks are a follow-up if churches need them (voice blasts and dial-in recording are provider-complete).
- `end_mpc`'s fallback lookup depends on Telnyx conference listing behavior; the in-memory fast path covers the common case.
- Switching providers mid-blast does not strand webhook-driven playback or teardown: Telnyx webhook handlers resolve the Telnyx provider directly (`LazyTelephonyProvider.for_telnyx`) rather than following the current selection, since a Telnyx event by definition concerns a Telnyx call. Residual limitation: the emergency-cancel path iterates active MPC names through the *currently selected* provider, so a provider switch with calls in flight can leave cancel unable to reach the old provider's legs until the calls end naturally; the per-recipient provider is not persisted (follow-up if needed).

## Alternatives rejected

- **Telnyx AMD (answering-machine detection):** rejected — it replaces rather than replicates Herald's deliberate early-speaking restart heuristic, adds per-call cost, and behaves inconsistently on short greetings.
- **`telnyx` Python SDK:** rejected — Herald's stdlib + `httpx` + `cryptography` footprint already covers every call; a new runtime dependency adds supply-chain surface for zero capability.
- **TeXML-only voice blasts:** rejected — TeXML `<Conference>` cannot emit per-participant speaking events, which the restart heuristic requires; Call Control conferences are the only event-capable path.
- **Sharing one webhook implementation across providers:** rejected — the signing schemes, event shapes, and XML dialects differ enough that parallel provider-specific handlers wired into shared services are clearer and keep Plivo behavior bit-for-bit stable.
