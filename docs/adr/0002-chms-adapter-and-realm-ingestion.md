# ADR 0002: ChMS adapter and Realm ingestion

## Status

Accepted — 2026-12-19

**Provenance:** `owner-approved` — Project owner (Xan), 2026-12-19. Durable sources: V1 ChMS scope decision & PRs #1, #2 (`Georg-Project/georg-herald`).

## Context

Churches often keep member and household contact data in a church management system (ChMS). ACS Technologies Realm is an important target, but Realm does not currently offer a public API available to ordinary self-hosted deployments. Requiring a live Realm integration would therefore block V1 and couple basic blast functionality to unavailable partner credentials.

## Decision

Recipient ingestion is isolated behind a clean `ChMSProvider` protocol with provider-independent `RecipientCandidate` values (`display_name`, `phone_raw`, `phone_type`, `source`, and `external_id`).

V1 ships these ingestion paths:

- `PastedTextProvider` for small ad-hoc lists copied from documents or email.
- `RealmCsvProvider` for Realm Custom Query or Dashboard CSV exports, auto-detecting common Realm column layouts.
- `GenericCsvProvider` for explicit CSV column mapping.
- `RealmApiProvider` as a feature-flagged stub implementing the same protocol. It is disabled until ACS partner API credentials and endpoint details are available.

Phone normalization, E.164 validation, encryption, HMAC hashing, deduplication, DNC exclusion, blast composition, cost estimation, and UI behavior operate only on normalized protocol output. They must not depend on Realm-specific fields.

## Alternatives considered

- **Blocking V1 on a live Realm partner API integration** — rejected: Realm does not currently offer a public API available to ordinary self-hosted deployments, so this would block V1 indefinitely on unavailable partner credentials and terms.
- **Coupling core blast/DNC models directly to the Realm CSV schema** — rejected: it would bake a vendor-specific export format into compliance-critical logic; instead all ingestion normalizes into provider-independent `RecipientCandidate` values behind the `ChMSProvider` protocol.

## Consequences

- Churches can use Realm exports immediately without waiting for an official API integration.
- The export format can evolve behind provider detection and mapping tests.
- Live ACS partner credentials can drop in later as configuration and provider implementation changes, without changing blast, DNC, or UI code.
- The feature-flagged stub must not perform network calls or imply production support before credentials and API terms are confirmed.
- Imported raw phone values are transient processing inputs; persisted recipient values are encrypted and lookup keys are HMAC hashes.
