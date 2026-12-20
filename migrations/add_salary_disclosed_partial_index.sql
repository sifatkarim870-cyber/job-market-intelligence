-- Step 2.4: Partial index for disclosed salaries so analytical queries skip
-- the ~77% undisclosed placeholder rows in salary.job_salaries.
CREATE INDEX IF NOT EXISTS idx_job_salaries_disclosed
    ON salary.job_salaries (job_id, posting_date)
    WHERE salary_disclosed = true;
