"""Shared email parsing helpers with enhanced context extraction."""

from __future__ import annotations

import re
from email import message_from_bytes
from email.header import decode_header as _decode_header
from email.utils import parseaddr
from typing import Optional


# Common signature delimiters and patterns
_SIGNATURE_PATTERNS = [
    re.compile(r"^--\s*$"),  # standard sig delimiter
    re.compile(r"^_{3,}"),  # ___
    re.compile(r"^-{3,}"),  # ---
    re.compile(r"^Sent from my ", re.IGNORECASE),
    re.compile(r"^Sent from Mail for ", re.IGNORECASE),
    re.compile(r"^Get Outlook for ", re.IGNORECASE),
    re.compile(r"^Envoyé de mon ", re.IGNORECASE),
    re.compile(r"^Von meinem .+ gesendet$", re.IGNORECASE),
]

_CLOSING_PATTERNS = [
    re.compile(r"^(best|kind|warm|many)?\s*(regards|wishes),?\s*$", re.IGNORECASE),
    re.compile(r"^(sincerely|cheers|thanks|thank you|thx|ta|ciao|all the best),?\s*$", re.IGNORECASE),
    re.compile(r"^(yours|cordially|respectfully),?\s*$", re.IGNORECASE),
    re.compile(r"^(best|bw|br|vg|lg|mfg),?\s*$", re.IGNORECASE),
    re.compile(r"^sent from ", re.IGNORECASE),
]


def decode_header_value(value: str | None) -> str:
    """Decode RFC 2047 encoded header value to plain string."""
    if not value:
        return ""
    parts = _decode_header(value)
    decoded = ""
    for part, enc in parts:
        if isinstance(part, bytes):
            decoded += part.decode(enc or "utf-8", errors="ignore")
        else:
            decoded += part
    return decoded


def extract_display_name(from_header: str | None) -> str:
    """Extract the human-readable display name from a From header.

    Returns the display name portion, or the email local part as fallback.
    Examples:
        "John Smith <john@example.com>" -> "John"
        "<john@example.com>" -> "John"
        "john@example.com" -> "John"
    """
    if not from_header:
        return ""
    decoded = decode_header_value(from_header)
    name, email = parseaddr(decoded)
    if name:
        # Return first name only for natural addressing
        first = name.split()[0] if name.split() else name
        # Strip quotes
        first = first.strip('"').strip("'")
        return first
    if email:
        local = email.split("@")[0]
        # Convert common patterns: john.smith -> John, j.smith -> J
        parts = re.split(r"[._-]", local)
        if parts:
            return parts[0].capitalize()
    return ""


def extract_email_address(from_header: str | None) -> str:
    """Extract just the email address from a From header."""
    if not from_header:
        return ""
    decoded = decode_header_value(from_header)
    _, email = parseaddr(decoded)
    return email or decoded


def extract_recipients(meta: dict) -> dict:
    """Extract To, CC, and all recipient email addresses from headers.

    Returns dict with keys: to, cc, all_recipients (list of email strings),
    to_display (list of display names), cc_display (list of display names).
    """
    to_raw = meta.get("To", "")
    cc_raw = meta.get("Cc", "") or meta.get("CC", "")

    to_addrs = _parse_address_list(decode_header_value(to_raw))
    cc_addrs = _parse_address_list(decode_header_value(cc_raw))

    return {
        "to": [addr for _, addr in to_addrs if addr],
        "cc": [addr for _, addr in cc_addrs if addr],
        "to_display": [name for name, _ in to_addrs if name],
        "cc_display": [name for name, _ in cc_addrs if name],
        "all_recipients": [addr for _, addr in to_addrs + cc_addrs if addr],
        "is_group": len(to_addrs) + len(cc_addrs) > 1,
    }


def _parse_address_list(header_value: str) -> list[tuple[str, str]]:
    """Parse a comma-separated list of email addresses."""
    if not header_value:
        return []
    # Simple split on comma, handling quoted names
    results = []
    for part in re.split(r",(?=(?:[^\"]*\"[^\"]*\")*[^\"]*$)", header_value):
        part = part.strip()
        if part:
            name, addr = parseaddr(part)
            if addr:
                results.append((name, addr))
    return results


def strip_signature(text: str) -> str:
    """Remove email signature from body text.

    Detects common signature delimiters and closing phrases,
    then truncates the text before the signature.
    """
    lines = text.splitlines()
    cutoff = len(lines)

    for i, line in enumerate(lines):
        stripped = line.strip()
        # Check signature delimiters
        for pattern in _SIGNATURE_PATTERNS:
            if pattern.match(stripped):
                cutoff = i
                break
        if cutoff < len(lines):
            break

        # Check closing phrases (only if followed by short lines — likely a name)
        for pattern in _CLOSING_PATTERNS:
            if pattern.match(stripped):
                # Verify: remaining lines should be short (name, title, phone, etc.)
                remaining = [l.strip() for l in lines[i + 1 :] if l.strip()]
                if len(remaining) <= 8 and all(len(l) < 80 for l in remaining):
                    cutoff = i
                    break
        if cutoff < len(lines):
            break

    return "\n".join(lines[:cutoff]).rstrip()


def clean_body_text(text: str) -> str:
    """Clean email body: strip HTML, quoted replies, and signatures."""
    import html

    if not text:
        return ""

    # Strip HTML if present
    if "<" in text and ">" in text:
        text = _strip_html(text)

    # Remove quoted replies
    lines = []
    for line in text.splitlines():
        if line.strip().startswith(">"):
            continue
        if line.lower().startswith("on ") and " wrote:" in line.lower():
            break
        # Also catch "From: ... Sent: ... To: ..." Outlook-style quote headers
        if re.match(r"^(From|Von|De)\s*:", line) and len(lines) > 3:
            break
        lines.append(line)

    cleaned = "\n".join(lines).strip()

    # Strip signature
    cleaned = strip_signature(cleaned)

    return cleaned


def _strip_html(text: str) -> str:
    """Convert HTML to plain text."""
    import html

    if not text:
        return ""
    # Remove script/style blocks
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", "", text)
    # Normalize HTML line breaks
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</(p|div|tr|li|h\d)>", "\n", text)
    # Drop remaining tags
    text = re.sub(r"(?s)<[^>]+>", "", text)
    return html.unescape(text)


def parse_message(raw_msg: bytes) -> tuple[dict, Optional[bytes]]:
    """Parse raw email bytes into headers dict and body bytes.

    Enhanced to include display names, CC, and cleaned header fields.
    """
    email_obj = message_from_bytes(raw_msg)
    headers = {k: v for k, v in email_obj.items()}

    # Add parsed convenience fields
    from_header = headers.get("From", "")
    headers["_sender_display_name"] = extract_display_name(from_header)
    headers["_sender_email"] = extract_email_address(from_header)
    headers["_recipients"] = extract_recipients(headers)
    headers["_subject_decoded"] = decode_header_value(headers.get("Subject", ""))

    payload_bytes: Optional[bytes] = None
    html_fallback: Optional[bytes] = None
    if email_obj.is_multipart():
        for part in email_obj.walk():
            ctype = part.get_content_type()
            if ctype == "application/json":
                payload_bytes = part.get_payload(decode=True)
                break
            if ctype == "text/plain" and payload_bytes is None:
                payload_bytes = part.get_payload(decode=True)
            if ctype == "text/html" and html_fallback is None:
                html_fallback = part.get_payload(decode=True)
        if payload_bytes is None and html_fallback is not None:
            payload_bytes = html_fallback
    else:
        payload_bytes = email_obj.get_payload(decode=True)
        if payload_bytes is None:
            payload_bytes = email_obj.get_payload().encode(errors="ignore")
    return headers, payload_bytes
