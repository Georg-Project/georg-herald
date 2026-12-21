# ADR 0003: Standalone-first and Platform seam

## Status

Accepted — 2026-12-19; amended for DEC-003 v2 — 2026-12-19

**Provenance:** `owner-approved` — Project owner (Xan), 2026-12-19. Durable sources: `Georg-Project/georg-architecture` `DEC-001`, `DEC-002`, `DEC-003` (`v1`/`v2`) & PRs #1, #4, #8, #12 (`Georg-Project/georg-herald`).

## Context

Georg architecture decisions `DEC-001`, `DEC-002`, and `DEC-003` require public product repositories to remain useful as standalone open-source software while allowing optional hosted-platform integration. Herald is public and licensed `AGPL-3.0-only`. If Platform services became mandatory, self-hosters would lose the ability to run the software and the repository would no longer be genuinely open.

## Decision

Herald is standalone-first. One deployment represents one church and uses one isolated SQLite WAL database. It boots, tests, migrates, and operates with no Georg Platform environment variables. Local authentication is the default.

OIDC is configured through a single provider selector with three modes:

1. **Disabled** (the default): local email/password authentication only.
2. **Georg preset**: Georg Platform OIDC using Authorization Code + PKCE. The Platform `org_id` is pinned in configuration and tokens or claims for another organization are rejected. Herald checks `GET /v1/orgs/{org_id}/entitlements/herald` fail-closed. Platform roles map only to `admin`, `sender`, and `viewer`; unknown or missing roles deny access. Logout uses RP-Initiated Logout where the issuer supports it. This is the only mode reported as `platform` by `/healthz`.
3. **Custom OIDC URL**: a church-controlled issuer such as Google Workspace, Microsoft 365, or Pocket ID, using Authorization Code + PKCE, issuer discovery, cached JWKS, and offline RS256/ES256 verification. Herald requires `email_verified=true`, can enforce one allowed email domain, matches existing local users by email, and provisions new users only as `viewer` unless an administrator later promotes them. No Platform organization or API URL is required; `/healthz` remains `standalone`.

OIDC state and nonce are single-use, time-limited, and browser-bound. Local break-glass admin authentication remains available in every mode; a password-backed local admin may repair OIDC configuration even when Georg entitlement enforcement is otherwise read-only. Configuration may come from environment variables or the admin Settings UI. Explicit `HERALD_OIDC_PROVIDER` environment configuration takes precedence over Settings UI values; when it is absent, complete legacy `HERALD_PLATFORM_OIDC_*` configuration is treated as the Georg preset for backwards compatibility, and otherwise the persisted Settings UI configuration is used. OIDC client secrets saved through the UI are encrypted at rest and are never rendered back into HTML or logs.

A `suspended` entitlement is restrictive but non-destructive: users may view existing state and export DNC data for compliance continuity, but may not send blasts, mutate settings, import recipients, or perform destructive actions.

Paid hosting orchestration, billing, customer subscription state, managed Plivo sub-accounts, and Platform metered spend caps remain outside this repository. Only narrow API contracts and configuration seams live here.

## Alternatives considered

- **Mandatory Georg Platform login/hosting** — rejected: it would strip self-hosters of the ability to run the software and the repository would no longer be genuinely open source.
- **Single-provider OIDC without a custom issuer mode** — rejected: churches with existing identity providers (Google Workspace, Microsoft 365, Pocket ID) would be forced onto Georg Platform even for purely standalone deployments, contradicting standalone-first; the three-mode selector keeps Platform strictly opt-in.

## Consequences

- Local development and CI do not need Platform credentials or network access.
- Platform code must degrade cleanly when settings are absent.
- Every privileged action needs a role decision independent of identity provider.
- Custom OIDC never grants `admin` implicitly; arbitrary OIDC group or role claims are ignored.
- Future managed-Plivo support must implement the existing telephony seam externally rather than embedding billing or hosting logic in core code.
- Repository documentation must continue to distinguish community-supported standalone behavior from proprietary Georg hosting operations.
