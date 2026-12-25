"""Unit tests for the P1.11 benefit tag -> ref.benefits mapping.

``BENEFIT_TAG_TO_NAMES`` / ``benefit_names_for_tags`` turn the comma-separated
``core.jobs.benefits_normalized`` tag string into canonical
``ref.benefits.benefit_name`` rows for ``bridge.job_benefits``.
"""

from __future__ import annotations

from job_market_intel.cleaning.qualification_mappers import (
    BENEFIT_TAG_TO_NAMES,
    benefit_names_for_tags,
)


def test_benefit_names_for_tags_maps_all_nine_tags() -> None:
    assert set(BENEFIT_TAG_TO_NAMES) == {
        "health_insurance",
        "dental_vision",
        "retirement_401k",
        "paid_time_off",
        "equity_stock_options",
        "parental_leave",
        "tuition_reimbursement",
        "relocation_assistance",
        "wellness_perks",
    }
    assert benefit_names_for_tags(None) == ()
    assert benefit_names_for_tags("") == ()
    assert benefit_names_for_tags("not_a_tag") == ()
    assert benefit_names_for_tags("health_insurance") == ("Health Insurance",)
    assert benefit_names_for_tags("dental_vision") == ("Dental Insurance", "Vision Insurance")
    assert benefit_names_for_tags("wellness_perks") == ("Wellness Perks",)
    assert benefit_names_for_tags("health_insurance, dental_vision ,health_insurance,unknown") == (
        "Health Insurance",
        "Dental Insurance",
        "Vision Insurance",
    )


def test_benefit_tag_mapping_targets_seed_benefits() -> None:
    """Seed parity: every canonical bridge target lives in seed/benefits.py.

    The live ref.benefits row for 'Wellness Perks' is inserted by
    migrations/p1_11_bridge_tables.sql, so the seed list must carry it too or
    a freshly seeded database would disagree with a migrated one.
    """
    from seed.benefits import _BENEFITS

    seeded = [name for name, _category, _desc in _BENEFITS]
    assert len(seeded) == len(set(seeded)), "seed/benefits.py has duplicate names"
    mapped = {name for names in BENEFIT_TAG_TO_NAMES.values() for name in names}
    assert mapped <= set(seeded)
    assert "Wellness Perks" in seeded
