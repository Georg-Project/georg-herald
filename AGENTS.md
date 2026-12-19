# Contributor and Agent Guide

## Stack

- Python 3.12, FastAPI, SQLAlchemy 2.0, Alembic, SQLite in WAL mode
- Plivo voice (Multiparty Call) and SMS behind provider protocols
- Jinja2 server-rendered UI planned for V1
- `cryptography` Fernet encryption and HMAC-SHA256 privacy primitives
- `pytest`, `ruff`, and `mypy` for verification

## Layout

- `src/herald/config.py` — environment-backed settings with standalone defaults
- `src/herald/db/` — ORM models, session factory, and Alembic migrations
- `src/herald/security/` — encryption, phone hashing, and signed media tokens
- `src/herald/providers/` — telephony and ChMS integration seams
- `src/herald/web/` — FastAPI application and future routes/UI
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

## Licensing

All contributions are under `AGPL-3.0-only`. Do not add secrets, live credentials, customer data, or raw phone-number fixtures.
