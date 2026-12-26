# ADR 0001: Plivo MPC voice and SMS channels

## Status

Accepted — 2026-12-19

**Provenance:** `owner-approved` — Project owner (Xan), 2026-12-19. Durable sources: V1 product brief & PRs #1, #3, #9 (`Georg-Project/georg-herald`).

**Amendment (owner-approved — Xan, 2026-12-26):** Herald starts voice-only by default via `HERALD_SMS_ENABLED=false`. No SMS code, schema, or webhook is removed; the full SMS implementation below is retained intact and becomes active when a deployment opts in with `HERALD_SMS_ENABLED=true`.

## Context

Churches need reliable voice broadcast delivery to both live answers and voicemail. Native answering-machine detection generally waits for enough audio to classify the far end, which creates an awkward delay for live humans and may incur an add-on charge. Plivo US outbound voice is approximately $0.0115/min before carrier or feature-specific charges, so an additional AMD fee materially affects cost-sensitive church broadcasts.

SMS is also required in V1. US application-to-person SMS has regulatory registration requirements and per-segment carrier costs. Sender identity affects answer rates, spam labeling, and onboarding friction.

## Decision

### Voice delivery

Use Plivo Multiparty Call (MPC) as the primary voice engine. Calls are created with `stay_alone=true`; Herald subscribes to `participant-speak-events` and handles `ParticipantSpeakStart`/`ParticipantSpeakStop`. If the far side begins speaking inside the configured early window (default 20 seconds), Herald restarts the announcement audio, capped by `mpc_max_restarts` (default 3). This uses MPC timing as a practical voicemail restart mechanism with zero additional live-human delay and no dedicated AMD add-on cost.

Native AMD remains a fallback behind the same telephony interface. It may be preferable for providers or regions where MPC events are unavailable, but it is not the default because classification delay can cause a live recipient to hear silence or a clipped greeting.

### Caller ID and STIR/SHAKEN

Herald supports two caller-ID onboarding paths:

1. **Plivo-rented DID.** Plivo controls the number and can sign calls with Attestation A. This is the cleanest deliverability path but requires the church to use a new caller ID.
2. **Verified Caller ID OTP on the church's existing US number.** The church verifies ownership through Plivo OTP and keeps a familiar caller ID. This normally receives Attestation B rather than full Attestation A. Herald paces calls (`HERALD_DEFAULT_CPS`, default 2.0) and exposes conservative sending guidance because high-volume traffic from a less-strongly attested number is more vulnerable to spam flagging.

The selected mode is stored as `caller_id_attestation` (`plivo_did`, `verified_external`, or `unknown`) so the UI can explain the tradeoff and enforce appropriate warnings.

### SMS

Use Plivo SMS in V1. Before confirmation, Herald estimates GSM-7 versus UCS-2 encoding, segment count, and approximate cost. Planning assumes roughly $0.011–$0.012 per segment including carrier surcharges, but actual provider pricing is reconciled where available. SMS `STOP` and `UNSTOP` callbacks are mirrored into the shared channel-aware DNC list when Herald is awake. Plivo enforces those keywords carrier-side even when Herald is asleep and rejects blocked outbound SMS at zero cost with `error_code=200`; because Plivo message history is metadata-only and does not expose inbound bodies or suppression-list export, the provider seam instead exposes paginated outbound DND-block metadata. Herald reconciles those records on startup and before each SMS blast, mirrors recipients for the sender being reconciled into SMS DNC, persists a sender-scoped reconciliation watermark atomically, and uses each draft's saved sender before dispatch, and treats synchronization as best-effort because Plivo remains the enforcement layer. The UI gates US A2P sending on 10DLC readiness rather than treating an unregistered sender as production-ready.

### Provider seam

All telephony access goes through `TelephonyProvider`: MPC lifecycle, audio playback control, SMS, caller-ID verification, 10DLC readiness, and webhook signature validation. V1's production implementation is BYO Plivo. The seam intentionally leaves room for future external Georg-managed Plivo sub-accounts without changing blast, DNC, or UI logic.

## Alternatives considered

- **Native answering-machine detection (AMD) by default** — rejected: classification delay can cause a live recipient to hear silence or a clipped greeting, and dedicated AMD may incur an add-on charge on top of cost-sensitive per-minute voice pricing. MPC speak-event timing provides a zero-delay voicemail restart heuristic instead; native AMD remains a non-default fallback.
- **Inbound-body-pull SMS reconciliation** — rejected: Plivo Message History is metadata-only and omits inbound bodies, so inbound `STOP`/`UNSTOP` content cannot be re-fetched after the fact. Reconciliation instead uses paginated outbound DND-block (`error_code=200`) metadata, with Plivo remaining the carrier-side enforcement layer.

## Consequences

- MPC event handling becomes core voice logic and must be tested carefully.
- Voicemail restart behavior is heuristic; early-window and restart caps limit repeated or late audio restarts.
- Churches must choose between strongest attestation with a Plivo DID and familiarity with a verified existing number.
- SMS cost remains an estimate until provider billing data is reconciled.
- Georg-hosted Herald remains always-on; optional idle-shutdown is limited to self-hosted deployments and uses a sanity timeout so wedged blasts cannot block sleep forever.
- Provider-specific types and credentials must not leak outside the telephony adapter.
