"""SMS segmentation: GSM-7 vs UCS-2 encoding detection and cost estimation."""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

# Plivo base rate plus average US carrier surcharge, per segment (USD).
PLIVO_BASE_PER_SEGMENT = 0.0077
DEFAULT_CARRIER_SURCHARGE = 0.0040
DEFAULT_RATE_PER_SEGMENT = PLIVO_BASE_PER_SEGMENT + DEFAULT_CARRIER_SURCHARGE  # 0.0117

GSM7_BASIC = (
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞ\x1bÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?"
    "¡ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà"
)
# Extended GSM-7 chars require an escape septet, counting as 2 septets.
GSM7_EXTENDED = set("^{}\\[]~|€")

GSM7_SINGLE_LIMIT = 160
GSM7_MULTI_SEGMENT = 153
UCS2_SINGLE_LIMIT = 70
UCS2_MULTI_SEGMENT = 67


def gsm7_septet_count(text: str) -> int | None:
    """Number of GSM-7 septets needed, or None if the text requires UCS-2."""
    count = 0
    for ch in text:
        if ch in GSM7_EXTENDED:
            count += 2
        elif ch in GSM7_BASIC:
            count += 1
        else:
            return None
    return count


def detect_encoding(body: str) -> Literal["gsm7", "ucs2"]:
    return "gsm7" if gsm7_septet_count(body) is not None else "ucs2"


def count_segments(body: str) -> int:
    """Number of SMS segments a message body will be billed as."""
    if not body:
        return 1
    septets = gsm7_septet_count(body)
    if septets is not None:
        if septets <= GSM7_SINGLE_LIMIT:
            return 1
        return math.ceil(septets / GSM7_MULTI_SEGMENT)
    # UCS-2 billing counts UTF-16 code units, not Unicode code points:
    # characters outside the BMP (e.g. most emoji) consume two units each.
    length = len(body.encode("utf-16-le")) // 2
    if length <= UCS2_SINGLE_LIMIT:
        return 1
    return math.ceil(length / UCS2_MULTI_SEGMENT)


@dataclass(frozen=True)
class SmsCostEstimate:
    recipient_count: int
    encoding: Literal["gsm7", "ucs2"]
    segments_per_message: int
    total_segments: int
    cost_usd: float


def format_sms_body(
    body: str,
    append_opt_out_footer: bool = True,
    footer: str = "Reply STOP to opt out",
) -> str:
    """Append the opt-out footer unless the body already mentions STOP."""
    if not append_opt_out_footer:
        return body
    if "stop" in body.lower():
        return body
    return f"{body}\n{footer}"


def estimate_sms_cost(
    recipient_count: int,
    body: str,
    append_opt_out_footer: bool = True,
    rate_per_segment: float = DEFAULT_RATE_PER_SEGMENT,
) -> SmsCostEstimate:
    """Estimated USD cost of an SMS broadcast at Plivo base + avg. US carrier surcharge."""
    if recipient_count < 0:
        raise ValueError("recipient_count must be non-negative")
    final_body = format_sms_body(body, append_opt_out_footer)
    encoding = detect_encoding(final_body)
    segments = count_segments(final_body)
    total = segments * recipient_count
    return SmsCostEstimate(
        recipient_count=recipient_count,
        encoding=encoding,
        segments_per_message=segments,
        total_segments=total,
        cost_usd=round(total * rate_per_segment, 4),
    )
