# Georg Herald

Herald is a church phone and SMS broadcast application. It helps a church maintain recipient lists, record or upload announcements, respect a shared voice/SMS do-not-contact list, estimate cost before sending, and deliver voice or text broadcasts through Plivo.

Herald is **standalone-first**: it runs as a single FastAPI application with SQLite and no external Georg services. OIDC single sign-on is optional: churches can choose the Georg Platform preset (with entitlement checks) or a custom OIDC issuer while retaining local break-glass authentication.

## Quickstart

### Local development

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -e '.[dev]'
export HERALD_SECRET_KEY='change-me-for-local-development'
alembic upgrade head
uvicorn herald.web.app:create_app --factory --reload
```

The standalone health check is `GET http://localhost:8000/healthz`.

Run quality checks:

```bash
ruff check src tests
mypy src
pytest
```

### Docker

```bash
cp .env.example .env  # optional; set HERALD_SECRET_KEY and HERALD_BASE_URL
docker compose up --build
```

SQLite state is stored in the `./data` volume. See [the self-hosting runbook](docs/runbooks/self-hosting.md) for HTTPS webhooks, Plivo onboarding, backup, and recovery.

## Documentation

- [Architecture](docs/architecture.md)
- [ADR 0001: Plivo MPC voice and SMS channels](docs/adr/0001-plivo-mpc-voice-and-sms-channels.md)
- [ADR 0002: ChMS adapter and Realm ingestion](docs/adr/0002-chms-adapter-and-realm-ingestion.md)
- [ADR 0003: Standalone-first and Platform seam](docs/adr/0003-standalone-first-and-platform-seam.md)
- [Self-hosting runbook](docs/runbooks/self-hosting.md)
- [Implementation backlog](docs/backlog.md)

## License

Herald is free software licensed under the GNU Affero General Public License version 3.0 only (`AGPL-3.0-only`). See [LICENSE](LICENSE).
