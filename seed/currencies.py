"""
Seeds ref.currencies (ISO 4217).

Initial set: the ~40 currencies most relevant to global remote-work job
markets (covers every currency likely to appear across RemoteOK, Indeed,
LinkedIn, Glassdoor postings in year one). Extend this list — it's just
data — as new markets are onboarded; no code change required.
"""

from __future__ import annotations

from sqlalchemy import Connection

from .base import SeedResult, upsert_many

CURRENCIES: list[dict] = [
    {"iso_code": "USD", "currency_name": "United States Dollar", "symbol": "$"},
    {"iso_code": "AZN", "currency_name": "Azerbaijani Manat", "symbol": "AZN"},
    {"iso_code": "SOS", "currency_name": "Somali Shilling", "symbol": "SOS"},
    {"iso_code": "NPR", "currency_name": "Nepalese Rupee", "symbol": "NPR"},
    {"iso_code": "FJD", "currency_name": "Fijian Dollar", "symbol": "FJD"},
    {"iso_code": "AFN", "currency_name": "Afghan Afghani", "symbol": "Ø‹"},
    {"iso_code": "EUR", "currency_name": "Euro", "symbol": "€"},
    {"iso_code": "GBP", "currency_name": "British Pound Sterling", "symbol": "£"},
    {"iso_code": "CAD", "currency_name": "Canadian Dollar", "symbol": "$"},
    {"iso_code": "AUD", "currency_name": "Australian Dollar", "symbol": "$"},
    {"iso_code": "NZD", "currency_name": "New Zealand Dollar", "symbol": "$"},
    {"iso_code": "CHF", "currency_name": "Swiss Franc", "symbol": "Fr"},
    {"iso_code": "JPY", "currency_name": "Japanese Yen", "symbol": "¥"},
    {"iso_code": "CNY", "currency_name": "Chinese Yuan Renminbi", "symbol": "¥"},
    {"iso_code": "INR", "currency_name": "Indian Rupee", "symbol": "₹"},
    {"iso_code": "SGD", "currency_name": "Singapore Dollar", "symbol": "$"},
    {"iso_code": "HKD", "currency_name": "Hong Kong Dollar", "symbol": "$"},
    {"iso_code": "AED", "currency_name": "UAE Dirham", "symbol": "د.إ"},
    {"iso_code": "SAR", "currency_name": "Saudi Riyal", "symbol": "﷼"},
    {"iso_code": "ILS", "currency_name": "Israeli New Shekel", "symbol": "₪"},
    {"iso_code": "SEK", "currency_name": "Swedish Krona", "symbol": "kr"},
    {"iso_code": "NOK", "currency_name": "Norwegian Krone", "symbol": "kr"},
    # Added for the alfred source. Alfred publishes no baseSalary at all
    # (0 of 10 postings measured), so no amount is ever stored against this --
    # but get_currency_id_by_code looks the code up on every row and returns
    # NULL with a warning for an unknown one, and a country whose default
    # currency cannot resolve is a hole in the reference data rather than a
    # property of the country.
    {"iso_code": "ISK", "currency_name": "Icelandic Krona", "symbol": "kr."},
    {"iso_code": "DKK", "currency_name": "Danish Krone", "symbol": "kr"},
    {"iso_code": "PLN", "currency_name": "Polish Zloty", "symbol": "zł"},
    {"iso_code": "CZK", "currency_name": "Czech Koruna", "symbol": "Kč"},
    {"iso_code": "HUF", "currency_name": "Hungarian Forint", "symbol": "Ft"},
    {"iso_code": "RON", "currency_name": "Romanian Leu", "symbol": "lei"},
    {"iso_code": "TRY", "currency_name": "Turkish Lira", "symbol": "₺"},
    {"iso_code": "ZAR", "currency_name": "South African Rand", "symbol": "R"},
    {"iso_code": "NGN", "currency_name": "Nigerian Naira", "symbol": "₦"},
    {"iso_code": "KES", "currency_name": "Kenyan Shilling", "symbol": "KSh"},
    {"iso_code": "EGP", "currency_name": "Egyptian Pound", "symbol": "£"},
    {"iso_code": "BRL", "currency_name": "Brazilian Real", "symbol": "R$"},
    {"iso_code": "MXN", "currency_name": "Mexican Peso", "symbol": "$"},
    {"iso_code": "ARS", "currency_name": "Argentine Peso", "symbol": "$"},
    {"iso_code": "CLP", "currency_name": "Chilean Peso", "symbol": "$"},
    {"iso_code": "COP", "currency_name": "Colombian Peso", "symbol": "$"},
    {"iso_code": "PHP", "currency_name": "Philippine Peso", "symbol": "₱"},
    {"iso_code": "IDR", "currency_name": "Indonesian Rupiah", "symbol": "Rp"},
    {"iso_code": "MYR", "currency_name": "Malaysian Ringgit", "symbol": "RM"},
    {"iso_code": "THB", "currency_name": "Thai Baht", "symbol": "฿"},
    {"iso_code": "VND", "currency_name": "Vietnamese Dong", "symbol": "₫"},
    {"iso_code": "KRW", "currency_name": "South Korean Won", "symbol": "₩"},
    {"iso_code": "PKR", "currency_name": "Pakistani Rupee", "symbol": "₨"},
    {"iso_code": "BDT", "currency_name": "Bangladeshi Taka", "symbol": "৳"},
    # Added for blmis_bt (Bhutan): BLMIS is Bhutan's state labour-market job
    # portal and every posting quotes a numeric monthly starting salary in
    # ngultrum. CleanedJob requires the home-market currency on every row, and
    # Bhutan (BT) had no ref.currencies row at all.
    {"iso_code": "BTN", "currency_name": "Bhutanese Ngultrum", "symbol": "Nu."},
    {"iso_code": "UAH", "currency_name": "Ukrainian Hryvnia", "symbol": "₴"},
    # Added for Emploitic (Algeria): listings carry no salary field, but
    # the cleaner asserts DZD as the home-market currency for CleanedJob's
    # required currency field, so the ref row must exist.
    {"iso_code": "DZD", "currency_name": "Algerian Dinar", "symbol": "دج"},
    # Added for Job.am (Armenia): same reasoning as DZD above — job.am's
    # payloads carry no salary anywhere, the cleaner asserts AMD as the
    # home-market currency for CleanedJob's required field, and without
    # this row every job.am insert logs "No ref.currencies row for
    # iso_code='AMD'" (observed on the first real run, 2026-10-05).
    {"iso_code": "AMD", "currency_name": "Armenian Dram", "symbol": "֏"},
    # Round 2: currencies needed for the audit-driven non-tech/global
    # sources (Africa, MENA, South/SE Asia) added to ref.sources over time.
    {"iso_code": "MUR", "currency_name": "Mauritian Rupee", "symbol": "₨"},
    {"iso_code": "MAD", "currency_name": "Moroccan Dirham", "symbol": "د.م."},
    {"iso_code": "TND", "currency_name": "Tunisian Dinar", "symbol": "د.ت"},
    {"iso_code": "GHS", "currency_name": "Ghanaian Cedi", "symbol": "₵"},
    {"iso_code": "UGX", "currency_name": "Ugandan Shilling", "symbol": "USh"},
    {"iso_code": "TZS", "currency_name": "Tanzanian Shilling", "symbol": "TSh"},
    {"iso_code": "ETB", "currency_name": "Ethiopian Birr", "symbol": "Br"},
    {"iso_code": "RWF", "currency_name": "Rwandan Franc", "symbol": "RF"},
    {"iso_code": "XOF", "currency_name": "West African CFA Franc", "symbol": "CFA"},
    {"iso_code": "XAF", "currency_name": "Central African CFA Franc", "symbol": "FCFA"},
    {"iso_code": "DJF", "currency_name": "Djiboutian Franc", "symbol": "Fdj"},
    {"iso_code": "AOA", "currency_name": "Angolan Kwanza", "symbol": "Kz"},
    {"iso_code": "ZMW", "currency_name": "Zambian Kwacha", "symbol": "ZK"},
    {"iso_code": "MZN", "currency_name": "Mozambican Metical", "symbol": "MT"},
    {"iso_code": "BWP", "currency_name": "Botswana Pula", "symbol": "P"},
    {"iso_code": "MGA", "currency_name": "Malagasy Ariary", "symbol": "Ar"},
    {"iso_code": "TWD", "currency_name": "New Taiwan Dollar", "symbol": "NT$"},
    {"iso_code": "JOD", "currency_name": "Jordanian Dinar", "symbol": "د.ا"},
    {"iso_code": "KWD", "currency_name": "Kuwaiti Dinar", "symbol": "د.ك"},
    {"iso_code": "BHD", "currency_name": "Bahraini Dinar", "symbol": ".د.ب"},
    {"iso_code": "QAR", "currency_name": "Qatari Riyal", "symbol": "ر.ق"},
    {"iso_code": "OMR", "currency_name": "Omani Rial", "symbol": "ر.ع."},
    {"iso_code": "LBP", "currency_name": "Lebanese Pound", "symbol": "£"},
    # Added for KARIERA.mk (North Macedonia). The board carries no salary
    # field, but the cleaner asserts the home-market currency for
    # CleanedJob's required currency field, and a country whose default
    # currency cannot resolve is a hole in the reference data.
    {"iso_code": "MKD", "currency_name": "Macedonian Denar", "symbol": "ден"},
    # Added for the Tecoloco Central-America siblings (gt/ni/hn): each board
    # carries no salary field, but the cleaner asserts the home-market currency
    # for CleanedJob's required currency field.
    {"iso_code": "GTQ", "currency_name": "Guatemalan Quetzal", "symbol": "Q"},
    {"iso_code": "NIO", "currency_name": "Nicaraguan Cordoba", "symbol": "C$"},
    {"iso_code": "HNL", "currency_name": "Honduran Lempira", "symbol": "L"},
    # Added for rabota.md (Moldova): the board carries salary text but not
    # always a numeric field, and the cleaner needs the home-market currency
    # for CleanedJob's required currency column.
    {"iso_code": "MDL", "currency_name": "Moldovan Leu", "symbol": "L"},
    # Added for rabota.by (Belarus): same board family, and the cleaner needs
    # the home-market currency for CleanedJob's required currency column even
    # when an ad discloses no salary.
    {"iso_code": "BYN", "currency_name": "Belarusian Ruble", "symbol": "Br"},
    # Added for trudvsem_ru (Russia's official open-data vacancy feed): the
    # cleaner asserts the home-market currency on every row, and ref.currencies
    # carried no RUB row even though superjob_ru also names RUB.
    {"iso_code": "RUB", "currency_name": "Russian Ruble", "symbol": "₽"},
    # Added for myjobs_mm (Myanmar): the board's JSON-LD baseSalary currency is
    # MMK and the cleaner needs the home-market currency for rows that disclose
    # no pay.
    {"iso_code": "MMK", "currency_name": "Myanmar Kyat", "symbol": "K"},
    # Added for hh_kz (HeadHunter Kazakhstan): the board's home-market currency
    # and the cleaner needs it for rows that disclose no pay.
    {"iso_code": "KZT", "currency_name": "Kazakhstani Tenge", "symbol": "₸"},
    # Added for hh_uz (HeadHunter Uzbekistan): same reason as its Kazakh
    # sibling.
    {"iso_code": "UZS", "currency_name": "Uzbekistani Som", "symbol": "so'm"},
    # Added for konzerta_pa (Konzerta Panamá): the board's home-market currency,
    # matching the already-built pa_computrabajo_com.
    {"iso_code": "PAB", "currency_name": "Panamanian Balboa", "symbol": "B/."},
    # Added for bumeran_ve (Bumeran Venezuela): the board's Navent locale
    # formats salary as "Bs." (bolívares), so the cleaner needs VES.
    {"iso_code": "VES", "currency_name": "Venezuelan Bolívar Soberano", "symbol": "Bs."},
    # Added for trinidadjob_tt (Trinidad and Tobago): the board's home-market
    # currency, which the cleaner needs for rows that disclose no pay.
    {"iso_code": "TTD", "currency_name": "Trinidad and Tobago Dollar", "symbol": "TT$"},
    # Added for jobsearchmalawi_com (Malawi): the board's home-market currency,
    # which the cleaner needs for rows that disclose no pay.
    {"iso_code": "MWK", "currency_name": "Malawian Kwacha", "symbol": "MK"},
    # Added for tecoloco_cr (Costa Rica): the board's home-market currency, which
    # the cleaner needs for rows that disclose no pay.
    {"iso_code": "CRC", "currency_name": "Costa Rican Colon", "symbol": "CRC"},
    # Added for tecoloco_do (Dominican Republic): the board's home-market
    # currency, which the cleaner needs for rows that disclose no pay.
    {"iso_code": "DOP", "currency_name": "Dominican Peso", "symbol": "RD$"},
    # Added for jobszimbabwe_co_zw (Zimbabwe): the board's home-market currency
    # (Zimbabwe Gold, the ZiG introduced in 2024), which the cleaner needs for
    # rows that disclose no pay.
    {"iso_code": "ZWG", "currency_name": "Zimbabwe Gold", "symbol": "ZiG"},
    # Added for topjobs_lk (Sri Lanka) and the existing ikman_lk rows: the
    # board carries no salary field, but its cleaner asserts the home-market
    # currency for CleanedJob's required currency column, and Sri Lanka's
    # default currency had no ref row at all.
    {"iso_code": "LKR", "currency_name": "Sri Lankan Rupee", "symbol": "Rs"},
    # Added for emploi_cd (DR Congo): the sampled ads publish no salary, but
    # CleanedJob requires a currency for every row, and the Congolese franc had
    # no ref row at all. The rate added to salary_standardization.py is the
    # 19 Nov 2026 reference (1 USD = 2,311.79 CDF).
    {"iso_code": "CDF", "currency_name": "Congolese Franc", "symbol": "FC"},
    # Added for revolico_cu (Cuba): revolico.com is a Cuban classifieds site
    # whose Empleos "Ofertas de Empleo" category is a jobs board, and Cuba had
    # no ref.currencies row at all. CleanedJob needs the home-market currency for
    # rows that disclose no pay. No FX rate is added to salary_standardization.py
    # on purpose: revolico's ``price`` field is unreliable (55 of 102 sampled ads
    # carry none, and many of the rest carry a placeholder "1"), so no row is
    # treated as a disclosed salary and no conversion is ever attempted.
    {"iso_code": "CUP", "currency_name": "Cuban Peso", "symbol": "$MN"},
    # Added for zangia_mn (Mongolia): zangia.mn is Mongolia's long-running
    # job board and Mongolia had no ref.currencies row at all. CleanedJob
    # needs the home-market currency for every row, and the board quotes a
    # monthly wage in tugrik, so a MNT rate is added to
    # salary_standardization.py (1 USD ~ 3,400 MNT).
    {"iso_code": "MNT", "currency_name": "Mongolian Tugrik", "symbol": "MNT"},
    # P1.7: the 2026 bulk HTML-scraper registrations named home-market
    # currencies with no ref row, so those boards stored NULL currency_ids
    # (get_currency_id_by_code logs a warning and returns None) and their
    # disclosed amounts could never normalize. BOB/PEN/PYG are the
    # Computrabajo Bolivia/Peru/Paraguay siblings; RSD is named by the
    # three Serbian boards (helloworld_rs, nsz_gov_rs, poslovi_infostud_com).
    {"iso_code": "BOB", "currency_name": "Bolivian Boliviano", "symbol": "Bs"},
    {"iso_code": "PEN", "currency_name": "Peruvian Sol", "symbol": "S/"},
    {"iso_code": "PYG", "currency_name": "Paraguayan Guarani", "symbol": "Gs"},
    {"iso_code": "RSD", "currency_name": "Serbian Dinar", "symbol": "RSD"},
]


def seed_currencies(conn: Connection) -> SeedResult:
    return upsert_many(
        conn,
        schema="ref",
        table_name="currencies",
        rows=CURRENCIES,
        conflict_cols=("iso_code",),
    )
