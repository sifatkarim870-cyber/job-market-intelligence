"""P1.10: PII redaction policy (cleaning/pii_redaction.py).

Scrubs emails, ``mailto:`` links and phone numbers from description text;
personal names and unrecognized formats are deliberately NOT scrubbed (the
documented decision in the module docstring).
"""

from __future__ import annotations

from job_market_intel.cleaning.pii_redaction import (
    REDACTED,
    contains_pii,
    scrub_pii,
)


class TestContainsPii:
    def test_email_detected(self) -> None:
        assert contains_pii("Apply at john.doe@example.com today") is True

    def test_phone_detected(self) -> None:
        assert contains_pii("Call +1 555-123-4567") is True
        assert contains_pii("Call (212) 555-0142") is True

    def test_mailto_detected(self) -> None:
        assert contains_pii("Mail: mailto:hr@acme.test") is True

    def test_clean_text_not_detected(self) -> None:
        assert contains_pii("We are hiring a senior engineer in Berlin.") is False

    def test_none_and_empty_not_detected(self) -> None:
        assert contains_pii(None) is False
        assert contains_pii("") is False


class TestScrubPii:
    def test_email_replaced_with_token(self) -> None:
        out = scrub_pii("Email john.doe@example.com or visit our site")
        assert "john.doe@example.com" not in out
        assert REDACTED in out

    def test_phone_replaced(self) -> None:
        out = scrub_pii("Call +1 555-123-4567 now")
        assert "+1 555-123-4567" not in out

    def test_mailto_link_replaced(self) -> None:
        out = scrub_pii("mailto:hr@acme.test")
        assert "mailto:" not in out
        assert "hr@acme.test" not in out
        assert REDACTED in out

    def test_plain_text_unchanged(self) -> None:
        text = "We are hiring a senior engineer in Berlin, Germany."
        assert scrub_pii(text) == text

    def test_none_passes_through(self) -> None:
        assert scrub_pii(None) is None

    def test_already_redacted_text_is_stable(self) -> None:
        text = f"Contact {REDACTED} or call {REDACTED}"
        assert scrub_pii(text) == text

    def test_date_sequence_not_mangled(self) -> None:
        text = "Posted on 2024-01-15 and closes 2024-02-01."
        assert scrub_pii(text) == text
