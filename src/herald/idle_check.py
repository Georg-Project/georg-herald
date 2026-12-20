"""CLI idle-shutdown readiness check.

Exits 0 when safe to sleep and 1 when active work requires the host to stay up.
"""

from __future__ import annotations

import argparse
import json

from herald.config import HeraldSettings
from herald.db.session import create_database_engine, create_session_factory
from herald.idle import evaluate_idle_readiness


def main() -> int:
    parser = argparse.ArgumentParser(description="Check whether Herald is safe to idle-shutdown")
    parser.add_argument("--database-url", default=None, help="override HERALD_DATABASE_URL")
    args = parser.parse_args()
    settings = HeraldSettings()
    if args.database_url:
        settings.database_url = args.database_url
    engine = create_database_engine(settings)
    try:
        factory = create_session_factory(engine)
        with factory() as session:
            readiness = evaluate_idle_readiness(
                session,
                sanity_timeout_minutes=settings.idle_sanity_timeout_minutes,
            )
        print(json.dumps(readiness.as_dict(), sort_keys=True))
        return 0 if readiness.idle_safe else 1
    finally:
        engine.dispose()


if __name__ == "__main__":
    raise SystemExit(main())
