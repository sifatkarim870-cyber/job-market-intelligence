-- P1.6 - provenance + precision for salary.currency_exchange_rates.
--
-- WHY THIS EXISTS
-- ---------------
-- P1.6 replaces the retired in-code static dict
-- (normalization/salary_standardization.py:_USD_CONVERSION_RATES) with dated
-- rows in salary.currency_exchange_rates, keyed by (currency_id, rate_date)
-- and looked up as the newest rate_date <= a salary row's posting_date.
-- Two schema gaps blocked that:
--
--   1. The table had no provenance column, so a populated row could not say
--      which free public feed (or identity/derivation) produced the rate.
--      `source` is NOT NULL and non-blank: every row records provenance.
--   2. rate_to_usd was numeric(14,6). Six decimal places destroy small-value
--      rates: IRT (~0.00000492 USD per Toman), IDR (~0.000060), VND
--      (~0.000038) would lose 1-2 significant digits before any salary math.
--      Widened to numeric(28,16) (12 integer digits, 16 decimals).
--
-- The table had 0 rows in the live and test databases when this migration
-- was authored (verified 2026-12-23), so widening is catalog-only and no
-- existing data is rewritten. The migration is still written defensively so
-- re-running it is safe, and if someone applies it to a populated table the
-- nullable-add -> backfill-'unspecified' -> NOT NULL sequence succeeds.
--
-- Idempotent: safe to re-run.
-- Down migration:
--   ALTER TABLE salary.currency_exchange_rates DROP CONSTRAINT IF EXISTS ck_exchange_rates_source_not_blank;
--   ALTER TABLE salary.currency_exchange_rates DROP COLUMN IF EXISTS source;
--   ALTER TABLE salary.currency_exchange_rates ALTER COLUMN rate_to_usd TYPE numeric(14,6);
--   (do not run the down migration after populating rates with values that do
--    not fit numeric(14,6) -- e.g. IRT/IDR/VND -- without archiving them first)

BEGIN;
SET LOCAL lock_timeout = '5s';

ALTER TABLE salary.currency_exchange_rates
    ALTER COLUMN rate_to_usd TYPE numeric(28,16);

ALTER TABLE salary.currency_exchange_rates
    ADD COLUMN IF NOT EXISTS source text;

UPDATE salary.currency_exchange_rates
   SET source = 'unspecified'
 WHERE source IS NULL;

ALTER TABLE salary.currency_exchange_rates
    ALTER COLUMN source SET NOT NULL;

ALTER TABLE salary.currency_exchange_rates
    DROP CONSTRAINT IF EXISTS ck_exchange_rates_source_not_blank;

ALTER TABLE salary.currency_exchange_rates
    ADD CONSTRAINT ck_exchange_rates_source_not_blank CHECK (length(btrim(source)) > 0);

COMMENT ON COLUMN salary.currency_exchange_rates.source IS
    'Provenance of this rate row: free public feed name (fawazahmed0/currency-api; fxratesapi.com/historical), identity (USD=1), or explicit derivation (IRT=10*IRR, because Iranian boards quote whole Toman = 10 Rial). Populated by scripts/sync_fx_rates.py (P1.6).';

COMMENT ON COLUMN salary.currency_exchange_rates.rate_to_usd IS
    'USD value of one unit of the row currency on rate_date (1 / provider units-per-USD quote; numeric(28,16) since P1.6 so IRT/IDR/VND keep significant digits).';

COMMIT;

-- Verification (expected after applying, before the sync):
--   SELECT column_name, data_type, numeric_precision, numeric_scale, is_nullable
--     FROM information_schema.columns
--    WHERE table_schema = 'salary' AND table_name = 'currency_exchange_rates'
--    ORDER BY ordinal_position;
-- Expected: rate_to_usd numeric(28,16) NOT NULL; source text NOT NULL;
--           ck_exchange_rates_source_not_blank present.
