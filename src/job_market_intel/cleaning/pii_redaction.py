"""P1.10: PII redaction policy for stored description text.

WHAT IS SCRUBBED
----------------
Email addresses, ``mailto:`` links and phone numbers are replaced with the
``[REDACTED]`` token wherever they appear in the stored analytical description
text (``core.job_descriptions.description_clean`` and ``description_en``).
Patterns are deliberately conservative to keep false positives low:

    - email: the usual local@domain.tld shape;
    - phone: North-American 10-digit and international ``+ccc`` forms with
      optional parentheses/dashes/dots/spaces (3-3-4 digit core);
    - ``mailto:`` scheme remnants.

WHAT IS NOT SCRUBBED (documented decision, P1.10)
-------------------------------------------------
Personal names are NOT scrubbed: the corpus contains no reliable structure to
distinguish an applicant/contact person's name from an employer/manager/role
name, and a name redactor would corrupt far more legitimate content than the
privacy it would buy. Other formats the regexes do not recognise (e.g. exotic
international phone shapes, shortened numbers like "call 555-1234", instant-
messenger handles) also stay as-is, noted in the dataset card rather than
guessed at. The policy is a bounded, deterministic redaction, not a general
privacy classifier.

Consumers can rely on ``core.job_descriptions.pii_scrubbed`` being true for
every row that has passed through this policy (the ingestion path and the
P1.10 backfill both run it). Re-running ``scrub_pii`` is idempotent: already-
redacted text contains no matches and is returned unchanged.
"""

from __future__ import annotations

import re

#: The replacement token. Unambiguous and searchable.
REDACTED = "[REDACTED]"

_EMAIL_RE = re.compile(r"[a-z0-9._%+\-]+@[a-z0-9.\-]+\.[a-z]{2,}", re.I)
_MAILTO_RE = re.compile(r"mailto:[^\s<>'\"]+", re.I)
#: Conservative phone shapes: optional intl country code ("+1 "), optional
#: area-code parentheses, then a 3-3-4 digit core with -, ., space or nothing
#: between groups. Look-arounds stop the match from eating a longer digit run
#: (a 15-digit order number is not a phone).
_PHONE_RE = re.compile(
    r"(?<![\d])(?:\+?\d{1,3}[\s.\-]?)?(?:\(\d{2,5}\)[\s.\-]?)?"
    r"(?:\d{3}[\s.\-]?\d{4}|\d{3}[\s.\-]?\d{3}[\s.\-]?\d{4})(?![\d])",
    re.I,
)


def contains_pii(text: str | None) -> bool:
    """True when ``text`` carries a redactable email/phone/mailto pattern."""
    if not text:
        return False
    return bool(_MAILTO_RE.search(text) or _EMAIL_RE.search(text) or _PHONE_RE.search(text))


def scrub_pii(text: str | None) -> str | None:
    """Redact emails, mailto links and phone numbers; return None for None."""
    if not text:
        return text
    redacted = _MAILTO_RE.sub(REDACTED, text)
    redacted = _EMAIL_RE.sub(REDACTED, redacted)
    redacted = _PHONE_RE.sub(REDACTED, redacted)
    return redacted
