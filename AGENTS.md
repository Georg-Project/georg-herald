# Contributor and Agent Guide

## Stack

- Python 3.12, FastAPI, SQLAlchemy 2.0, Alembic, SQLite in WAL mode
- Plivo voice (Multiparty Call) and SMS behind provider protocols
- Jinja2 server-rendered UI
- `cryptography` Fernet encryption and HMAC-SHA256 privacy primitives
- `pytest`, `ruff`, and `mypy` for verification

## Layout

- `src/herald/config.py` — environment-backed settings with standalone defaults
- `src/herald/db/` — ORM models, session factory, and Alembic migrations
- `src/herald/security/` — encryption, phone hashing, and signed media tokens
- `src/herald/providers/` — telephony and ChMS integration seams
- `src/herald/web/` — FastAPI application, routes, webhooks, and Jinja2 UI
- `docs/` — durable architecture, ADRs, runbooks, and backlog
- `tests/` — unit and migration tests

## Commands

```bash
pip install -e '.[dev]'
ruff check src tests
mypy src
pytest
alembic upgrade head
```

All three quality gates must pass before opening or updating a pull request. Run migrations against a scratch SQLite database when changing models.

## Architecture boundaries

- The application must boot and pass tests with zero external services and zero Georg Platform environment variables.
- Plivo is accessed only through `TelephonyProvider`; ChMS access goes through `ChMSProvider`.
- Never store unencrypted credentials or phone numbers. Use HMAC phone hashes for DNC and deduplication.
- Never log raw phone numbers, credentials, tokens, or webhook secrets.
- Blast execution must enforce recipient, CPS, and spend caps before and during sending.
- Georg Platform OIDC and entitlements are opt-in. Standalone local auth remains the default.

## Repository self-sufficiency

This repository is the durable source of truth. Every architecture decision, operational runbook, and backlog item must be kept current in `docs/` in the same pull request as the code change. Do not rely on chat history, external documents, or undocumented institutional knowledge.

## Governance & Architect Charter

This project adopts **Architect Charter `v1.2.0`** (source: `account-upload:account-architect-standards@1.2.0`, adopted: `2026-12-20`, parent charter: `Georg-Project/georg-architecture/CHARTER.md`, owner: Georg Herald Architect / project owner Xan). All existing rules and approval gates above are preserved and continue to apply.

**Local exception (deliberate):** this is a public `AGPL-3.0-only` repository (`DEC-001` / `DEC-002`). Paid hosting orchestration, billing, and private parish operational details/credentials stay outside this repository in private operational storage, referenced by safe pointer only — never committed.

### Authority & Privacy

| Action | Who |
|---|---|
| Merge to `main` | Project owner (Xan) only (PRs require explicit merge approval) |
| Deploy / operate production | Project owner (Xan) or explicitly approved deploy session |
| Grant access / manage secrets / DNS | Project owner (Xan) |
| Observe / open PRs / run local & CI checks | Contributors and authorized workers |

Observation is separate from production action; roles, skills, and handoffs grant no new authority. Never assume a private branch exists in this public repository.

**One-architect default:** `georg-herald` is a leaf domain with 0 subordinate architects. **Ordinary worker briefing:** implementation workers receive only task-relevant rules, constraints, documentation duties, and escalation paths — no architect succession or recursive reporting duties.

**Suggested review cadence** (suggested review points, not scheduled tasks): a ~monthly drift check against code/runbooks and a ~quarterly fresh repository-only Loss Test review. Keep distinguishing **tested recovery** from **documented assumptions**; reviews never authorize live restores or destructive tests.

## Licensing

All contributions are under `AGPL-3.0-only`. Do not add secrets, live credentials, customer data, or raw phone-number fixtures.
