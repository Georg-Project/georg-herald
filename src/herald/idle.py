"""Idle-shutdown readiness evaluation for self-hosted Herald deployments."""

from __future__ import annotations

from dataclasses import asdict, dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from herald.db.models import (
    Blast,
    BlastRecipient,
    BlastStatus,
    DialInRecordingSession,
    DialInSessionStatus,
    RecipientStatus,
)

IN_FLIGHT_STATUSES = (
    RecipientStatus.QUEUED,
    RecipientStatus.DIALING,
    RecipientStatus.ANSWERED,
    RecipientStatus.VOICEMAIL_RESTARTED,
)


@dataclass(frozen=True)
class IdleReadiness:
    idle_safe: bool
    active_blasts: int
    in_flight_recipients: int
    wedged_blasts: int
    active_dialin_sessions: int = 0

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

    def aware(value: datetime) -> datetime:
        return value if value.tzinfo is not None else value.replace(tzinfo=UTC)

    # A blast is marked COMPLETED when dispatch finishes queueing provider work,
    # not when every call has hung up. Base readiness on recipient activity for
    # every blast rather than only rows still marked RUNNING.
    activity_stmt = (
        select(
            Blast,
            func.count(BlastRecipient.id),
            func.max(BlastRecipient.updated_at),
        )
        .join(BlastRecipient, BlastRecipient.blast_id == Blast.id)
        .where(
            BlastRecipient.status.in_(IN_FLIGHT_STATUSES),
            Blast.status.notin_((BlastStatus.DRAFT, BlastStatus.CONFIRMED)),
        )
        .group_by(Blast.id)
    )
    in_flight = 0
    active_blasts = 0
    wedged_blasts = 0
    for blast, count, latest_updated in session.execute(activity_stmt).all():
        if blast.status == BlastStatus.RUNNING:
            activity_time = aware(blast.started_at or blast.created_at)
        else:
            activity_time = aware(latest_updated or blast.completed_at or blast.created_at)
        if activity_time >= cutoff:
            active_blasts += 1
            in_flight += int(count)
        elif blast.status == BlastStatus.RUNNING:
            wedged_blasts += 1
    # Active dial-in recording sessions are live phone calls (or PINs a caller
    # is about to use); sleeping the host mid-recording would drop the call.
    # Sessions self-expire within the PIN TTL, so this can never wedge the host.
    dialin_stmt = select(func.count(DialInRecordingSession.id)).where(
        DialInRecordingSession.status.in_(
            (DialInSessionStatus.PENDING, DialInSessionStatus.RECORDING)
        ),
        DialInRecordingSession.expires_at > current,
    )
    active_dialin = int(session.execute(dialin_stmt).scalar_one())
    return IdleReadiness(
        idle_safe=active_blasts == 0 and active_dialin == 0,
        active_blasts=active_blasts,
        in_flight_recipients=in_flight,
        wedged_blasts=wedged_blasts,
        active_dialin_sessions=active_dialin,
    )
