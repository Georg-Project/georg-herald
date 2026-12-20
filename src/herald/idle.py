"""Idle-shutdown readiness evaluation for self-hosted Herald deployments."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from herald.db.models import Blast, BlastRecipient, BlastStatus, RecipientStatus

IN_FLIGHT_STATUSES = (RecipientStatus.QUEUED, RecipientStatus.DIALING)


@dataclass(frozen=True)
class IdleReadiness:
    idle_safe: bool
    active_blasts: int
    in_flight_recipients: int
    wedged_blasts: int

    def as_dict(self) -> dict[str, int | bool]:
        return asdict(self)


def evaluate_idle_readiness(
    session: Session,
    *,
    sanity_timeout_minutes: int,
    now: datetime | None = None,
) -> IdleReadiness:
    """Evaluate whether a self-hosted host can safely sleep.

    RUNNING blasts older than the sanity timeout are reported as wedged but do
    not hold the host awake indefinitely; only non-stale in-flight work blocks sleep.
    """
    current = now or datetime.now(UTC)
    cutoff = current - timedelta(minutes=sanity_timeout_minutes)
    running_stmt = select(Blast).where(Blast.status == BlastStatus.RUNNING)
    running = list(session.execute(running_stmt).scalars().all())

    def blast_time(blast: Blast) -> datetime:
        value = blast.started_at or blast.created_at
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    fresh_ids = [blast.id for blast in running if blast_time(blast) >= cutoff]
    wedged_ids = [blast.id for blast in running if blast_time(blast) < cutoff]
    in_flight = 0
    active_blasts: set[str] = set()
    if fresh_ids:
        count_stmt = (
            select(BlastRecipient.blast_id, func.count())
            .where(
                BlastRecipient.blast_id.in_(fresh_ids),
                BlastRecipient.status.in_(IN_FLIGHT_STATUSES),
            )
            .group_by(BlastRecipient.blast_id)
        )
        for blast_id, count in session.execute(count_stmt).all():
            if count:
                active_blasts.add(str(blast_id))
                in_flight += int(count)
    return IdleReadiness(
        idle_safe=not active_blasts,
        active_blasts=len(active_blasts),
        in_flight_recipients=in_flight,
        wedged_blasts=len(wedged_ids),
    )
