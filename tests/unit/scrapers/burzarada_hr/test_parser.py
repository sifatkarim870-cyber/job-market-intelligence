"""Unit tests for Burza rada HZZ (Croatia) vacancy parser."""

from __future__ import annotations

from job_market_intel.scrapers.burzarada_hr.models import RawBurzaradaHrJob
from job_market_intel.scrapers.burzarada_hr.parser import BurzaradaHrParser

SAMPLE_HZZ_HTML = """
<!DOCTYPE html>
<html>
<head>
    <title>Burza rada - Radno mjesto</title>
</head>
<body>
    <main id="ctl00_MainContent">
        <div>
            <h1>SOBAR-SOBARICA / ČISTAČ -ČISTAČICA</h1>
            <div>Radno mjesto</div>
            <div>Mjesto rada:</div>
            <div>VARAŽDINSKE TOPLICE, VARAŽDINSKA ŽUPANIJA</div>
            <div>Broj traženih radnika:</div>
            <div>1</div>
            <div>Vrsta zaposlenja:</div>
            <div>Na neodređeno; novootvoreni poslovi</div>
            <div>Radno vrijeme:</div>
            <div>Puno radno vrijeme</div>
            <div>Natječaj vrijedi od:</div>
            <div>29.11.2026.</div>
            <div>Natječaj vrijedi do:</div>
            <div>31.12.2026.</div>
            <div>Ostale informacije:</div>
            <div>Opis posla:</div>
            <div>Čistačica/sobarica održava urednost i čistoću soba.</div>
            <div>Poslodavac</div>
            <div>Poslodavac:</div>
            <div>BERNARDA NOVA d.o.o.</div>
        </div>
    </main>
</body>
</html>
"""

SAMPLE_MINIMAL_HTML = """
<!DOCTYPE html>
<html>
<head><title>Burza rada</title></head>
<body>
    <main>
        <div>VOZAČ / DOSTAVLJAČ</div>
        <div>Mjesto rada:</div>
        <div>ZAGREB</div>
        <div>Vrsta zaposlenja:</div>
        <div>Na određeno; sezonski</div>
        <div>Radno vrijeme:</div>
        <div>Nepuno radno vrijeme</div>
        <div>Natječaj vrijedi od:</div>
        <div>15.11.2026.</div>
        <div>Opis poslova:</div>
        <div>Dostava paketa na području grada Zagreba. Poznavanje engleski jezik.</div>
        <div>Poslodavac:</div>
        <div>DOSTAVA EXPRESS d.o.o.</div>
    </main>
</body>
</html>
"""


def test_parse_full_hzz_vacancy() -> None:
    """Verify full HTML extraction for a standard HZZ vacancy."""
    parser = BurzaradaHrParser()
    raw = RawBurzaradaHrJob(
        url="https://burzarada.hzz.hr/RadnoMjesto_Ispis.aspx?WebSifra=168439565",
        job_id="168439565",
        html_content=SAMPLE_HZZ_HTML,
    )
    cleaned = parser.parse_job(raw)

    assert cleaned.source_job_id == "168439565"
    assert cleaned.job_title == "SOBAR-SOBARICA / ČISTAČ -ČISTAČICA"
    assert cleaned.company_name == "BERNARDA NOVA d.o.o."
    assert cleaned.location_cleaned == "VARAŽDINSKE TOPLICE, VARAŽDINSKA ŽUPANIJA, Croatia"
    assert str(cleaned.posting_date).startswith("2026-11-29")
    assert str(cleaned.closing_date).startswith("2026-12-31")
    assert cleaned.employment_type_code == "full_time"
    assert cleaned.currency_iso_code == "EUR"
    assert "održava urednost" in cleaned.description_clean


def test_parse_minimal_hzz_vacancy() -> None:
    """Verify fallback description pluralization and part-time mapping."""
    parser = BurzaradaHrParser()
    raw = RawBurzaradaHrJob(
        url="https://burzarada.hzz.hr/RadnoMjesto_Ispis.aspx?WebSifra=168500001",
        job_id="168500001",
        html_content=SAMPLE_MINIMAL_HTML,
    )
    cleaned = parser.parse_job(raw)

    assert cleaned.source_job_id == "168500001"
    assert cleaned.job_title == "VOZAČ / DOSTAVLJAČ"
    assert cleaned.company_name == "DOSTAVA EXPRESS d.o.o."
    assert cleaned.location_cleaned == "ZAGREB, Croatia"
    assert str(cleaned.posting_date).startswith("2026-11-15")
    assert cleaned.employment_type_code == "part_time"
    assert "Dostava paketa" in cleaned.description_clean
    assert "Engleski" in cleaned.skills
