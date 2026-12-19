"""Inbound SMS classification (Plivo DND keyword handling)."""

from __future__ import annotations

from typing import Literal

OPT_OUT_KEYWORDS = {"STOP", "END", "QUIT", "CANCEL", "UNSUBSCRIBE", "UNSUB", "STOP ALL", "STOPALL"}
OPT_IN_KEYWORDS = {"START", "UNSTOP"}


def classify_inbound_sms(text: str) -> Literal["opt_out", "opt_in", "other"]:
    normalized = " ".join(text.strip().upper().split())
    if normalized in OPT_OUT_KEYWORDS:
        return "opt_out"
    if normalized in OPT_IN_KEYWORDS:
        return "opt_in"
    return "other"
