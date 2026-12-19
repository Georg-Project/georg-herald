"""MPC voice state machine: voicemail detection, audio restart, opt-out, teardown."""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Literal

# Plivo voice rate (US, per minute) — used as default for cost estimation.
DEFAULT_VOICE_RATE_PER_MIN = 0.0115
BILLING_INCREMENT_SECONDS = 60


class MpcEvent(StrEnum):
    PARTICIPANT_JOIN = "ParticipantJoin"
    PARTICIPANT_SPEAK_START = "ParticipantSpeakStart"
    PARTICIPANT_SPEAK_STOP = "ParticipantSpeakStop"
    PARTICIPANT_AUDIO_START = "ParticipantAudioStart"
    PARTICIPANT_AUDIO_STOP = "ParticipantAudioStop"
    PARTICIPANT_DIGIT_INPUT = "ParticipantDigitInput"
    PARTICIPANT_EXIT = "ParticipantExit"
    MPC_END = "MPCEnd"


@dataclass(frozen=True)
class MpcAction:
    """An action emitted by the engine for the caller to execute."""

    kind: Literal[
        "PlayAudio",
        "RestartAudio",
        "EndMpc",
        "OptOutVoice",
        "MarkCompleted",
        "MarkFailed",
    ]
    audio_url: str | None = None
    digit: str | None = None
    reason: str | None = None


@dataclass
class MpcCallState:
    """Mutable per-call state tracked by the engine."""

    mpc_name: str
    call_uuid: str
    audio_url: str
    joined_at: float | None = None
    speaking: bool = False
    restart_count: int = 0
    restart_in_flight: bool = False
    status: str = "initiated"
    completed: bool = False
    events_seen: list[str] = field(default_factory=list)


class MpcVoiceEngine:
    """Pure, deterministic state machine processing Plivo MPC callback events.

    The engine owns no I/O: it consumes events and returns actions the caller
    executes against the telephony provider. This keeps every branch testable.
    """

    def __init__(
        self,
        restart_window_seconds: float = 20.0,
        max_restarts: int = 3,
        opt_out_digit: str = "9",
    ) -> None:
        self.restart_window_seconds = restart_window_seconds
        self.max_restarts = max_restarts
        self.opt_out_digit = opt_out_digit

    def handle_event(
        self,
        state: MpcCallState,
        event: str,
        event_time: float | None = None,
        digit: str | None = None,
        exit_cause: str | None = None,
    ) -> list[MpcAction]:
        now = event_time if event_time is not None else time.monotonic()
        state.events_seen.append(event)
        actions: list[MpcAction] = []

        if state.completed:
            return actions

        if event == MpcEvent.PARTICIPANT_JOIN:
            state.joined_at = now
            state.status = "playing"
            actions.append(MpcAction(kind="PlayAudio", audio_url=state.audio_url))

        elif event == MpcEvent.PARTICIPANT_SPEAK_START:
            state.speaking = True

        elif event == MpcEvent.PARTICIPANT_SPEAK_STOP:
            state.speaking = False
            within_window = (
                state.joined_at is not None
                and (now - state.joined_at) <= self.restart_window_seconds
            )
            if within_window and state.restart_count < self.max_restarts:
                state.restart_count += 1
                state.restart_in_flight = True
                state.status = "voicemail_restarted"
                actions.append(MpcAction(kind="RestartAudio", audio_url=state.audio_url))
            # Late speech or cap reached: human on the line or too many restarts;
            # no action — audio simply plays out.

        elif event == MpcEvent.PARTICIPANT_AUDIO_STOP:
            if state.restart_in_flight:
                # The stop belongs to a restart cycle; the fresh play is already
                # underway, so clear the flag instead of ending the call.
                state.restart_in_flight = False
            else:
                actions.append(MpcAction(kind="EndMpc", reason="audio_finished"))
                state.status = "ending"

        elif event == MpcEvent.PARTICIPANT_DIGIT_INPUT:
            if digit is not None and digit == self.opt_out_digit:
                actions.append(MpcAction(kind="OptOutVoice", digit=digit))
                actions.append(MpcAction(kind="EndMpc", reason="opt_out"))
                state.status = "opted_out"

        elif event in (MpcEvent.PARTICIPANT_EXIT, MpcEvent.MPC_END):
            state.completed = True
            failure_causes = {"no_answer", "busy", "failed", "rejected", "cancel"}
            if exit_cause and exit_cause.lower() in failure_causes:
                state.status = "failed"
                actions.append(MpcAction(kind="MarkFailed", reason=exit_cause))
            else:
                if state.status not in {"failed", "opted_out"}:
                    state.status = "completed"
                actions.append(MpcAction(kind="MarkCompleted", reason=exit_cause))

        return actions


def render_mpc_answer_xml(
    mpc_name: str,
    role: str = "customer",
    start_mpc_audio: bool = False,
) -> str:
    """Render a minimal Plivo XML document joining the named MPC.

    Used for fallback/answer URLs when Plivo fetches call instructions.
    """
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        "<Response>"
        "<MultiPartyCall"
        f' role="{role}"'
        f' startMpcAudio="{"true" if start_mpc_audio else "false"}"'
        f">{mpc_name}</MultiPartyCall>"
        "</Response>"
    )


def estimate_voice_cost(
    recipient_count: int,
    duration_seconds: float,
    rate_per_min: float = DEFAULT_VOICE_RATE_PER_MIN,
) -> float:
    """Estimated USD cost rounding each call up to Plivo's 60s billing increment."""
    if recipient_count < 0:
        raise ValueError("recipient_count must be non-negative")
    billable_minutes = (
        math.ceil(duration_seconds / BILLING_INCREMENT_SECONDS)
        if duration_seconds > 0
        else 0
    )
    return round(recipient_count * billable_minutes * rate_per_min, 4)
