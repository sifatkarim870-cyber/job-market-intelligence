-- Step 3.4: Track when a job description was scanned by skill_extraction.py
-- so jobs with 0 matching skills are not re-scanned on every batch run.
ALTER TABLE core.job_descriptions
    ADD COLUMN IF NOT EXISTS skills_extracted_at TIMESTAMPTZ;
