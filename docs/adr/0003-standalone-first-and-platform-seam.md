# ADR 0003: Standalone-first and Platform seam

## Status

Accepted — 2026-12-19

## Context

Georg architecture decisions `DEC-001`, `DEC-002`, and `DEC-003` require public product repositories to remain useful as standalone open-source software while allowing optional hosted-platform integration. Herald is public and licensed `AGPL-3.0-only`. If Platform services became mandatory, self-hosters would lose the ability to run the software and the repository would no longer be genuinely open.

## Decision

Herald is standalone-first. One deployment represents one church and uses one isolated SQLite WAL database. It boots, tests, migrates, and operates with no Georg Platform environment variables. Local authentication is the default.

Georg Platform integration is opt-in. When configured, it uses OIDC Authorization Code + PKCE. The Platform `org_id` is pinned in configuration and tokens or claims for another organization are rejected. Herald may check `GET /v1/orgs/{org_id}/entitlements/herald` fail-closed. Platform roles map only to `admin`, `sender`, and `viewer`; unknown or missing roles deny elevated access. Logout uses RP-Initiated Logout where the issuer supports it.

A `suspended` entitlement is restrictive but non-destructive: users may view existing state and export DNC data for compliance continuity, but may not send blasts, mutate settings, import recipients, or perform destructive actions.

Paid hosting orchestration, billing, customer subscription state, managed Plivo sub-accounts, and Platform metered spend caps remain outside this repository. Only narrow API contracts and configuration seams live here.

## Consequences

- Local development and CI do not need Platform credentials or network access.
- Platform code must degrade cleanly when settings are absent.
- Every privileged action needs a role decision independent of identity provider.
- Future managed-Plivo support must implement the existing telephony seam externally rather than embedding billing or hosting logic in core code.
- Repository documentation must continue to distinguish community-supported standalone behavior from proprietary Georg hosting operations.
