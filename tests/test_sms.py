"""Tests for SMS segmentation, cost estimation, and inbound classification."""

import pytest

from herald.sms.inbound import classify_inbound_sms
from herald.sms.segments import (
    count_segments,
    detect_encoding,
    estimate_sms_cost,
    format_sms_body,
)


def test_gsm7_single_segment() -> None:
    assert detect_encoding("Hello there") == "gsm7"
    assert count_segments("a" * 160) == 1


def test_gsm7_multi_segment() -> None:
    assert count_segments("a" * 161) == 2
    # 306 septets = exactly two 153-char segments
    assert count_segments("a" * 306) == 2
    assert count_segments("a" * 307) == 3


def test_gsm7_extended_chars_count_double() -> None:
    # 80 basic + 80 extended (each 2 septets) = 240 septets -> 2 segments
    body = "a" * 80 + "{" * 80
    assert detect_encoding(body) == "gsm7"
    assert count_segments(body) == 2
    for ch in "^{}\\[]~|€":
        assert count_segments(ch * 80) == 1  # 160 septets exactly
        assert count_segments(ch * 81) == 2  # 162 septets


def test_ucs2_emoji_segmentation() -> None:
    assert detect_encoding("Hello 🎉") == "ucs2"
    # use a BMP char outside GSM-7 (em dash) to test segment boundaries
    # precisely; note that "é" is inside the GSM-7 alphabet
    dash = "\u2014"
    assert detect_encoding(dash) == "ucs2"
    assert count_segments(dash * 70) == 1
    assert count_segments(dash * 71) == 2
    assert count_segments(dash * 134) == 2
    assert count_segments(dash * 135) == 3


def test_ucs2_non_ascii() -> None:
    cjk = "\u4e2d\u6587"
    assert detect_encoding(cjk) == "ucs2"
    assert count_segments(cjk * 20) == 1  # 40 BMP chars, one segment
    assert count_segments(cjk * 40) == 2  # 80 chars -> two 67-char segments


def test_empty_body_single_segment() -> None:
    assert count_segments("") == 1


def test_format_sms_body_appends_footer() -> None:
    out = format_sms_body("Service at 10am")
    assert "Service at 10am" in out
    assert "Reply STOP to opt out" in out


def test_format_sms_body_idempotent() -> None:
    once = format_sms_body("Service at 10am")
    twice = format_sms_body(once)
    assert twice == once
    # custom body already mentioning stop is untouched
    body = "Text STOP anytime"
    assert format_sms_body(body) == body


def test_format_sms_body_no_footer() -> None:
    assert format_sms_body("Hi", append_opt_out_footer=False) == "Hi"


def test_estimate_sms_cost() -> None:
    est = estimate_sms_cost(100, "Service at 10am")
    assert est.encoding == "gsm7"
    assert est.segments_per_message == 1
    assert est.total_segments == 100
    assert est.cost_usd == pytest.approx(100 * 0.0117, abs=1e-4)


def test_estimate_sms_cost_multi_segment() -> None:
    body = "a" * 200
    est = estimate_sms_cost(10, body, append_opt_out_footer=False)
    assert est.segments_per_message == 2
    assert est.total_segments == 20


def test_estimate_sms_cost_rejects_negative() -> None:
    with pytest.raises(ValueError):
        estimate_sms_cost(-1, "hi")


@pytest.mark.parametrize(
    "text",
    ["STOP", "stop", " Stop ", "END", "quit", "CANCEL", "unsubscribe", "UNSUB", "stop all"],
)
def test_opt_out_keywords(text: str) -> None:
    assert classify_inbound_sms(text) == "opt_out"


@pytest.mark.parametrize("text", ["START", "start", "UNSTOP", " unstop "])
def test_opt_in_keywords(text: str) -> None:
    assert classify_inbound_sms(text) == "opt_in"


@pytest.mark.parametrize(
    "text", ["hello", "please stop calling", "STOPPED", "start me up", ""]
)
def test_other_messages(text: str) -> None:
    assert classify_inbound_sms(text) == "other"
