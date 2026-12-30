from __future__ import annotations

import re
from typing import Any

_EMAIL_PATTERN = re.compile(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", re.IGNORECASE)
_NDR_MARKERS = (
    "undeliverable",
    "couldn't be delivered",
    "could not be delivered",
    "delivery has failed",
    "delivery status notification",
)
_INVALID_RECIPIENT_CODE = re.compile(r"\b5\.1\.(?:1|10)\b")
_INVALID_RECIPIENT_MARKERS = (
    "user unknown",
    "recipient not found",
    "recipient address not found",
    "mailbox does not exist",
    "no such user",
    "invalid recipient address",
)
_NON_RECIPIENT_MARKERS = (
    "delivery delayed",
    "delivery is delayed",
    "will keep trying",
    "temporary",
    "bad outbound sender",
    "sending email address",
    "sending e-mail address",
    "sender address",
    "sending limit",
    "suspected of sending spam",
    "not recognized as a valid sender",
    "as(42004)",
    "mailbox full",
)
_NON_RECIPIENT_CODE = re.compile(r"\b(?:5\.1\.8|5\.2\.2|5\.7\.\d+)\b")


def extract_permanent_bounce(message: dict[str, Any], known_destinations: set[str]) -> str | None:
    subject = str(message.get("subject") or "")
    preview = str(message.get("bodyPreview") or "")
    content = f"{subject}\n{preview}".casefold()
    # Sender restrictions and policy failures do not invalidate customer addresses.
    # Graph bodyPreview can truncate the diagnostic; require positive recipient-specific
    # evidence instead of treating a generic non-delivery report as a hard bounce.
    if _NON_RECIPIENT_CODE.search(content) or any(
        marker in content for marker in _NON_RECIPIENT_MARKERS
    ):
        return None
    if not any(marker in content for marker in _NDR_MARKERS):
        return None
    if not _INVALID_RECIPIENT_CODE.search(content) and not any(
        marker in content for marker in _INVALID_RECIPIENT_MARKERS
    ):
        return None
    candidates = {match.group(0).casefold() for match in _EMAIL_PATTERN.finditer(content)}
    matched = sorted(candidates & known_destinations)
    return matched[0] if len(matched) == 1 else None
