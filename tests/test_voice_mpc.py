"""Tests for the MPC voice state machine and voice cost estimation."""

import pytest

from herald.voice.mpc_engine import (
    MpcCallState,
    MpcEvent,
    MpcVoiceEngine,
    estimate_voice_cost,
    render_mpc_answer_xml,
)

AUDIO = "https://example.test/broadcast.mp3"


def make_state() -> MpcCallState:
    return MpcCallState(mpc_name="mpc-t", call_uuid="uuid-t", audio_url=AUDIO)


def make_engine() -> MpcVoiceEngine:
    return MpcVoiceEngine(restart_window_seconds=20.0, max_restarts=3, opt_out_digit="9")


def test_join_plays_audio_immediately() -> None:
    engine = make_engine()
    state = make_state()
    actions = engine.handle_event(state, MpcEvent.PARTICIPANT_JOIN, event_time=100.0)
    assert [a.kind for a in actions] == ["PlayAudio"]
    assert actions[0].audio_url == AUDIO
    assert state.joined_at == 100.0


def test_voicemail_restart_within_early_window() -> None:
    engine = make_engine()
    state = make_state()
    engine.handle_event(state, MpcEvent.PARTICIPANT_JOIN, event_time=100.0)
    engine.handle_event(state, MpcEvent.PARTICIPANT_SPEAK_START, event_time=105.0)
    actions = engine.handle_event(state, MpcEvent.PARTICIPANT_SPEAK_STOP, event_time=110.0)
    assert [a.kind for a in actions] == ["RestartAudio"]
    assert state.restart_count == 1
    assert state.status == "voicemail_restarted"
    assert state.restart_in_flight


def test_restart_cap_enforced() -> None:
    engine = make_engine()
    state = make_state()
    engine.handle_event(state, MpcEvent.PARTICIPANT_JOIN, event_time=100.0)
    for i in range(3):
        engine.handle_event(state, MpcEvent.PARTICIPANT_SPEAK_STOP, event_time=101.0 + i)
        # clear the in-flight flag as a fresh play would in production
        state.restart_in_flight = False
    actions = engine.handle_event(state, MpcEvent.PARTICIPANT_SPEAK_STOP, event_time=105.0)
    assert state.restart_count == 3
    assert actions == []


def test_late_speech_ignored() -> None:
    engine = make_engine()
    state = make_state()
    engine.handle_event(state, MpcEvent.PARTICIPANT_JOIN, event_time=100.0)
    actions = engine.handle_event(state, MpcEvent.PARTICIPANT_SPEAK_STOP, event_time=125.0)
    assert actions == []
    assert state.restart_count == 0


def test_audio_stop_ends_mpc_cleanly() -> None:
    engine = make_engine()
    state = make_state()
    engine.handle_event(state, MpcEvent.PARTICIPANT_JOIN, event_time=100.0)
    actions = engine.handle_event(state, MpcEvent.PARTICIPANT_AUDIO_STOP, event_time=140.0)
    assert [a.kind for a in actions] == ["EndMpc"]
    assert state.status == "ending"


def test_audio_stop_during_restart_does_not_end() -> None:
    engine = make_engine()
    state = make_state()
    engine.handle_event(state, MpcEvent.PARTICIPANT_JOIN, event_time=100.0)
    engine.handle_event(state, MpcEvent.PARTICIPANT_SPEAK_STOP, event_time=105.0)
    assert state.restart_in_flight
    actions = engine.handle_event(state, MpcEvent.PARTICIPANT_AUDIO_STOP, event_time=106.0)
    assert actions == []
    assert not state.restart_in_flight


def test_dtmf_opt_out() -> None:
    engine = make_engine()
    state = make_state()
    engine.handle_event(state, MpcEvent.PARTICIPANT_JOIN, event_time=100.0)
    actions = engine.handle_event(
        state, MpcEvent.PARTICIPANT_DIGIT_INPUT, event_time=110.0, digit="9"
    )
    kinds = [a.kind for a in actions]
    assert kinds == ["OptOutVoice", "EndMpc"]
    assert state.status == "opted_out"


def test_dtmf_other_digit_ignored() -> None:
    engine = make_engine()
    state = make_state()
    actions = engine.handle_event(
        state, MpcEvent.PARTICIPANT_DIGIT_INPUT, event_time=110.0, digit="5"
    )
    assert actions == []


def test_participant_exit_marks_completed() -> None:
    engine = make_engine()
    state = make_state()
    actions = engine.handle_event(state, MpcEvent.PARTICIPANT_EXIT, event_time=200.0)
    assert [a.kind for a in actions] == ["MarkCompleted"]
    assert state.completed


def test_participant_exit_failure_cause_marks_failed() -> None:
    engine = make_engine()
    state = make_state()
    actions = engine.handle_event(
        state, MpcEvent.PARTICIPANT_EXIT, event_time=200.0, exit_cause="no_answer"
    )
    assert [a.kind for a in actions] == ["MarkFailed"]
    assert state.status == "failed"


def test_mpc_end_marks_completed() -> None:
    engine = make_engine()
    state = make_state()
    actions = engine.handle_event(state, MpcEvent.MPC_END, event_time=200.0)
    assert [a.kind for a in actions] == ["MarkCompleted"]


def test_no_actions_after_completion() -> None:
    engine = make_engine()
    state = make_state()
    engine.handle_event(state, MpcEvent.PARTICIPANT_EXIT, event_time=200.0)
    assert engine.handle_event(state, MpcEvent.PARTICIPANT_SPEAK_STOP, event_time=201.0) == []


def test_render_mpc_answer_xml() -> None:
    xml = render_mpc_answer_xml("mpc_x")
    assert "<MultiPartyCall" in xml
    assert 'role="customer"' in xml
    assert ">mpc_x</MultiPartyCall>" in xml


def test_estimate_voice_cost_rounds_up_to_minute() -> None:
    # 10s call bills as a full minute per recipient
    assert estimate_voice_cost(1, 10) == pytest.approx(0.0115)
    # 61s bills as two minutes
    assert estimate_voice_cost(1, 61) == pytest.approx(0.0230)
    # 100 recipients x 30s => one minute each
    assert estimate_voice_cost(100, 30) == pytest.approx(100 * 0.0115)
    assert estimate_voice_cost(0, 60) == 0.0
    with pytest.raises(ValueError):
        estimate_voice_cost(-1, 30)
