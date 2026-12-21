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
ruff check src tests scripts
mypy src
python scripts/check_docs.py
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

This project adopts **Architect Charter `v1.4.0`** (canonical source: `XanC/architect-standards` `ARCHITECT-CHARTER.md` `v1.4.0`; local versioned copy: [`docs/ARCHITECT-CHARTER.md`](docs/ARCHITECT-CHARTER.md); adopted: `2026-12-21`; parent charter: `Georg-Project/georg-architecture/CHARTER.md`; owner: Georg Herald Architect / project owner Xan). All existing rules and approval gates above are preserved and continue to apply. Plugins distribute the charter but do not establish adoption; the adoption record here is authoritative.

### Decision history, provenance & open questions

ADRs in `docs/adr/` are the authoritative decision record: context, outcome, consequences, rejected alternatives + why, and provenance (`owner-approved` / `delegated` + authority + date + durable source). Retain rejected/withdrawn/superseded records, never reuse IDs, leave withdrawal pointers, and link reversals. Track unresolved questions in [`docs/open-questions.md`](docs/open-questions.md) with stable `Q-*` IDs, status, recommendation, decision authority, and review trigger.

### Documentation integrity

Each durable fact has a single authoritative home: ADR = why, architecture = structure, runbooks = operations, [`docs/recovery-findings.md`](docs/recovery-findings.md) = recovery defects & irreversible gates. Link rather than duplicate. Automated checks: `python scripts/check_docs.py` (tested in `tests/test_check_docs.py`) and config template parity in `tests/test_config_templates.py`.

### Independence of review

Agent/bot agreement (including Devin Review) is not independent corroboration; trace evidence to origin. Distinguish verification (matches spec) from validation (meets user need). Challenge consequential assumptions with counterexamples and report missing evidence / residual uncertainty.

### Implementation assignments & specification gaps

Every implementation assignment uses a short 8-part worker brief (owner/scope, exclusions/edit boundaries, authoritative rules, acceptance criteria, choice/escalation limits, doc duties, checks with expected coverage, evidence to return). When a spec is silent on observable behavior or a consequential choice within delegated authority, update its authoritative doc home in the same PR, record rationale, and flag for review (completion report alone is insufficient); pause and escalate ambiguities affecting architecture, security, compatibility, or product intent.

### Irreversible commitments & recovery findings

Require a pre-commitment gate (decider, point of no return, prerequisites, alternatives, recovery limits, required approvals) before irreversible/costly-to-reverse commitments: `HERALD_SECRET_KEY` creation/rotation, Plivo A2P 10DLC brand/campaign/DID linkage, public webhook paths. Track unresolved recovery findings in [`docs/recovery-findings.md`](docs/recovery-findings.md) under stable `LT-*` IDs; verify authorized successors can resolve any private pointer (a pointer alone does not prove recoverability).

### Validation completeness

Verify prerequisites, intended inputs, and actual non-empty execution before claiming success: 0 scanned files, 0 collected tests, stale builds, or unexpected skips cannot substantiate a pass.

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
