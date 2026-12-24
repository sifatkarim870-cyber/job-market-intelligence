"""P1.8: taxonomy expansion integrity.

The curated additions live in two places that must not drift:
``scripts.expand_normalized_titles.py`` (applied to the live DB) and
``seed/normalized_job_titles.py`` (a fresh seed must produce the same
taxonomy). These DB-free tests keep both lists valid and consistent; the
authoritative insert is the expand script (live), the seed mirrors it.
"""

from __future__ import annotations

from scripts.expand_normalized_titles import NEW_TITLES
from seed.normalized_job_titles import _TITLES


def _titles(entries: list[tuple]) -> list[str]:
    return [title for title, _family, _seniority in entries]


class TestExpandTitleList:
    def test_no_duplicate_titles_case_insensitive(self) -> None:
        titles = [t.lower() for t in _titles(NEW_TITLES)]
        assert len(titles) == len(set(titles))

    def test_titles_and_families_are_non_blank(self) -> None:
        for title, family, _seniority in NEW_TITLES:
            assert title and title.strip()
            assert family and family.strip()

    def test_seniority_values_are_within_documented_range(self) -> None:
        allowed = {None, 1, 2, 3, 4, 5, 6}  # see expand_normalized_titles.py header
        for _title, _family, seniority in NEW_TITLES:
            assert seniority in allowed


class TestExpandVsSeedParity:
    def test_every_expand_title_exists_in_seed(self) -> None:
        seed_set = {t.lower() for t in _titles(_TITLES)}
        missing = [t for t in _titles(NEW_TITLES) if t.lower() not in seed_set]
        assert missing == []

    def test_no_seed_duplicates_case_insensitive(self) -> None:
        titles = [t.lower() for t in _titles(_TITLES)]
        assert len(titles) == len(set(titles))
