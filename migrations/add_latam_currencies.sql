-- P1.7 - add BOB/PEN/PYG/RSD to ref.currencies.
--
-- WHY THIS EXISTS
-- ---------------
-- The 2026-10-21 bulk registration added 118 generic HTML-scraper boards,
-- among them four Latin American Computrabajo siblings and three Serbian
-- boards whose site configs name a home currency that ref.currencies did
-- not carry:
--
--   bo_computrabajo_com  -> BOB (Bolivian Boliviano)
--   pe_computrabajo_com  -> PEN (Peruvian Sol)
--   py_computrabajo_com  -> PYG (Paraguayan Guarani)
--   helloworld_rs / nsz_gov_rs / poslovi_infostud_com -> RSD (Serbian Dinar)
--
-- The impact is silent and contained: `get_currency_id_by_code` returns
-- NULL (with a per-row warning) for an unknown code, so every Computrabajo
-- Peru salary was stored with currency_id NULL and could never be
-- normalized, while PYG-carriers (and the RSD boards) stored amounts that
-- could not be converted to USD. Adding the ISO rows (a) unblocks the P1.7
-- currency remediation in scripts/backfill_salary_usd.py and
-- scripts/sync_fx_rates.py --extra-currencies, and (b) matches the
-- established pattern (add_uyu_currency.sql) of keeping ref.currencies
-- complete for every board the cleaners assert a home currency for.
--
-- Country default-currency pointers are updated only where ref.countries
-- already carries the row and no pointer exists (BO and PY have no
-- ref.countries row at all in the live corpus -- verified 2026-12-24 -- so
-- those UPDATEs are no-ops; CR already points at CRC). Idempotent: safe to
-- re-run.
--
-- Down migration (archive any salary/FX rows referencing these currency_ids
-- first; currency_id is on DELETE SET NULL for salary rows):
--   DELETE FROM salary.currency_exchange_rates
--    WHERE currency_id IN (SELECT currency_id FROM ref.currencies
--                          WHERE iso_code IN ('BOB','PEN','PYG','RSD'));
--   DELETE FROM ref.currencies WHERE iso_code IN ('BOB','PEN','PYG','RSD');

BEGIN;
SET LOCAL lock_timeout = '5s';

INSERT INTO ref.currencies (iso_code, currency_name, symbol) VALUES
    ('BOB', 'Bolivian Boliviano', 'Bs'),
    ('PEN', 'Peruvian Sol', 'S/'),
    ('PYG', 'Paraguayan Guarani', 'Gs'),
    ('RSD', 'Serbian Dinar', 'RSD')
ON CONFLICT (iso_code) DO NOTHING;

UPDATE ref.countries
SET default_currency_id = (SELECT currency_id FROM ref.currencies WHERE iso_code = 'BOB')
WHERE iso_code_2 = 'BO' AND default_currency_id IS NULL;

UPDATE ref.countries
SET default_currency_id = (SELECT currency_id FROM ref.currencies WHERE iso_code = 'PEN')
WHERE iso_code_2 = 'PE' AND default_currency_id IS NULL;

UPDATE ref.countries
SET default_currency_id = (SELECT currency_id FROM ref.currencies WHERE iso_code = 'PYG')
WHERE iso_code_2 = 'PY' AND default_currency_id IS NULL;

UPDATE ref.countries
SET default_currency_id = (SELECT currency_id FROM ref.currencies WHERE iso_code = 'RSD')
WHERE iso_code_2 = 'RS' AND default_currency_id IS NULL;

COMMIT;

-- Verification:
--   SELECT iso_code, currency_name FROM ref.currencies
--    WHERE iso_code IN ('BOB','PEN','PYG','RSD') ORDER BY iso_code;