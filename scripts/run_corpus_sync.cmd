@echo off
REM Wrapper for the corpus sync scheduled tasks.
REM
REM Two limits make this file necessary rather than convenient:
REM   * schtasks /tr accepts at most 261 characters, and the full python +
REM     script + --dest + log-redirect command exceeds that.
REM   * Task Scheduler has no native log redirection.
REM
REM --max-age-hours 20 makes the daily trigger and the logon trigger safe to
REM have both point here: whichever fires first does the work, the other sees a
REM fresh manifest and exits without downloading anything.

setlocal
set "REPO=D:\Research_Project\JobMarketAnalysisPlatform\DataBase\job-market-intel"
set "DEST=D:\Research_Project\JobMarketAnalysisPlatform\DataBase\corpus_backup"
set "LOGDIR=%DEST%\logs"
set "LOG=%LOGDIR%\sync.log"

REM Task Scheduler starts this wrapper with an empty WorkingDirectory
REM (C:\Windows\System32). Pin the cwd to the repo so relative paths inside the
REM Python steps (settings/.env, logs/, local artifacts) resolve consistently.
cd /d "%REPO%"
if errorlevel 1 (
  echo [run_corpus_sync] cannot change directory to "%REPO%"
  exit /b 1
)

if not exist "%LOGDIR%" mkdir "%LOGDIR%"
if not exist "%LOGDIR%" (
  echo [run_corpus_sync] cannot create log directory "%LOGDIR%"
  exit /b 1
)

REM P5.2: bound/rotate sync.log before this run appends to it (161 MB grew
REM historically; rotation is best-effort and must not fail the run).
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\rotate_backup_logs.py" >> "%LOG%" 2>&1

"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\sync_corpus_from_hf.py" --dest "%DEST%" --max-age-hours 20 >> "%LOG%" 2>&1
set "PULL_RC=%ERRORLEVEL%"

REM Phase 0.4: schema/migration parity gate (read-only). Every table the base
REM schema and migrations/ declare must exist in the local DB BEFORE we spend a
REM merge/export cycle building on it. A migration written but never applied
REM would otherwise be silent locally and fail every CI scrape that touches the
REM table ("relation does not exist") -- exactly the ops.reed_search_queue drift.
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\check_schema_parity.py" --db >> "%LOG%" 2>&1
set "PARITY_RC=%ERRORLEVEL%"

REM Fold CI's shards back into local BEFORE pushing. Order is load-bearing.
REM CI scrapes into an ephemeral container whose core.jobs starts empty, so its
REM rows exist only as HF shards. export_corpus_to_hf.py rebuilds shards/ from
REM local alone and DELETES every shard it did not just write, so an unmerged CI
REM row is destroyed by the very push meant to publish it. That is not
REM hypothetical: 10 of the 17 ledger paths were 404 before the merge existed.
REM Failing this step is still worth pushing for -- the merge only ever adds
REM rows -- so the failure is recorded and the push continues.
REM The pull half has already run by this point, so there is nothing left to
REM protect by swallowing a failure here. Previously this file ended with
REM "exit /b %PULL_RC%", which returned ONLY the pull's exit code: a merge or
REM export failure printed a line to the console, was written to the log, and
REM was then discarded. Task Scheduler reported result 0 -- success. That is
REM how a 401 Unauthorized on the HF publish step went unnoticed for hours on
REM 2026-10-13, with local and HF silently out of step the whole time.
REM Each stage's code is captured and the worst one is returned.
set "MERGE_RC=0"
set "TRANSLATE_RC=0"
set "SECTIONS_RC=0"
set "TITLE_RC=0"
set "CLASSIFY_RC=0"
set "SKILL_RC=0"
set "MATVIEW_RC=0"
set "EXPORT_RC=0"
set "MONITOR_RC=0"

"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\merge_incoming_shards.py" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] merge_incoming_shards FAILED, see sync.log
  set "MERGE_RC=1"
)

REM Pull and apply Kaggle GPU translations from HF before enriching.
REM --strict turns an unreachable overlay / failed chunk into a non-zero exit
REM instead of a warning the wrapper could not see.
echo [run_corpus_sync] applying Kaggle translations overlay from HF...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\apply_translations.py" --strict >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] apply_translations FAILED, see sync.log
  set "TRANSLATE_RC=1"
)

REM Enrich and classify newly merged rows before exporting back to HF
echo [run_corpus_sync] filling description sections...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\fill_description_sections.py" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] fill_description_sections FAILED, see sync.log
  set "SECTIONS_RC=1"
)

echo [run_corpus_sync] classifying titles...
REM Pass the absolute log dir: configure_logging(log_dir="logs") failed with
REM PermissionError [WinError 5] under Task Scheduler's System32 cwd.
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\run_title_classification_batch.py" --log-dir "%LOGDIR%" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] run_title_classification_batch FAILED, see sync.log
  set "TITLE_RC=1"
)

echo [run_corpus_sync] applying Kaggle classification overlay from HF...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\apply_classifications.py" --strict >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] apply_classifications FAILED, see sync.log
  set "CLASSIFY_RC=1"
)

REM P3.4: refresh analytics.skill_demand_daily (local-only table) after the
REM merge+enrich so it always reaches the latest posting date; ran before
REM export so a failed export cannot leave it behind.
echo [run_corpus_sync] refreshing skill demand daily...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\populate_skill_demand_daily.py" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] populate_skill_demand_daily FAILED, see sync.log
  set "SKILL_RC=1"
)

REM P3.5: refresh the materialized analytics.job_facts (owner grant applied by
REM migrations/analytics_job_facts_owner.sql).
echo [run_corpus_sync] refreshing analytics.job_facts materialized view...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\refresh_analytics_matviews.py" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] refresh_analytics_matviews FAILED, see sync.log
  set "MATVIEW_RC=1"
)

REM Push local -> HF. The requirement is that local and HF always agree, and a
REM pull-only sync cannot deliver that: any correction made on this laptop (a
REM re-resolved location, a merged row, an applied translation) would sit here
REM while HF kept serving the old values. That is exactly how 87,486 rows kept
REM a stale location on HF.
REM
REM P5.3: export mode. The default daily/logon run is --incremental. The weekly
REM "JMI Corpus Sync (weekly full)" task calls this wrapper with "full" as %1 to
REM force an authoritative --full snapshot once a week (the fallback that used
REM to run daily, trimming HF churn from ~11k shards/day to only changed
REM sources + one weekly full recount). The export flag is bound BEFORE the
REM merge guard so the mode survives a failed merge (export is skipped there).
set "EXPORT_MODE=--incremental"
if /I "%~1"=="full" set "EXPORT_MODE=--full"
REM
REM Export is SKIPPED when the merge failed. Export rebuilds shards/ from local
REM and deletes every shard it did not just write, so exporting after a failed
REM merge would delete the CI rows the merge was supposed to fold in. Failing
REM the sync is recoverable; deleting unmerged rows is not.
if "%MERGE_RC%"=="1" (
  echo [run_corpus_sync] merge FAILED -- SKIPPING export so unmerged CI shards are not deleted
  set "EXPORT_RC=1"
) else (
  REM P2.1: incremental export -- only sources whose rows changed since the
  REM ledger watermark are rebuilt and uploaded (unmodified shards untouched).
  REM P5.3: EXPORT_MODE selects --incremental for daily/logon runs and --full
  REM for the weekly full task ("full" as %1). --full is the explicit fallback
  REM for a fresh authoritative snapshot.
  "%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\export_corpus_to_hf.py" %EXPORT_MODE% >> "%LOG%" 2>&1
  if errorlevel 1 (
    echo [run_corpus_sync] export to HF FAILED, see sync.log
    set "EXPORT_RC=1"
  )
)

REM P5.3: record HF export health (error markers, 429 retries, commit churn,
REM rate-limit headers) into reports/hf_export_monitor_<date>.{json,md}. The
REM monitor is report-only and never uploads; its exit code is folded into the
REM final rc only when it actually found an HF error marker.
echo [run_corpus_sync] monitoring HF export health...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\monitor_hf_export.py" --log "%LOG%" >> "%LOG%" 2>&1
if errorlevel 1 (
  echo [run_corpus_sync] monitor_hf_export found HF error markers, see reports/
  set "MONITOR_RC=1"
)

set "FINAL_RC=0"
if not "%PULL_RC%"=="0"    set "FINAL_RC=1"
if not "%PARITY_RC%"=="0"  set "FINAL_RC=1"
if "%MERGE_RC%"=="1"      set "FINAL_RC=1"
if "%TRANSLATE_RC%"=="1"  set "FINAL_RC=1"
if "%SECTIONS_RC%"=="1"   set "FINAL_RC=1"
if "%TITLE_RC%"=="1"      set "FINAL_RC=1"
if "%CLASSIFY_RC%"=="1"   set "FINAL_RC=1"
if "%SKILL_RC%"=="1"      set "FINAL_RC=1"
if "%MATVIEW_RC%"=="1"    set "FINAL_RC=1"
if "%EXPORT_RC%"=="1"     set "FINAL_RC=1"
if "%MONITOR_RC%"=="1"    set "FINAL_RC=1"

if "%FINAL_RC%"=="0" (
  echo [run_corpus_sync] OK ^(pull^ parity^ merge^ enrich^ skill-demand^ job-facts^ export^ monitor^ all succeeded^)
) else (
  echo [run_corpus_sync] FAILED ^(pull=%PULL_RC% parity=%PARITY_RC% merge=%MERGE_RC% translate=%TRANSLATE_RC% sections=%SECTIONS_RC% title=%TITLE_RC% classify=%CLASSIFY_RC% skill=%SKILL_RC% matview=%MATVIEW_RC% export=%EXPORT_RC% monitor=%MONITOR_RC%^)
)

REM Phase 0.6 alert seed: a non-zero final rc must leave a visible alert
REM artifact (reports/SYNC_ALERT_<date>.json/.md) and, if configured, post to a
REM webhook. Never fails the sync: alerting returns 0 by design.
if not "%FINAL_RC%"=="0" (
  "%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\notify_sync_failure.py" --rc %FINAL_RC% --stage final --rc-by-stage "pull=%PULL_RC% parity=%PARITY_RC% merge=%MERGE_RC% translate=%TRANSLATE_RC% sections=%SECTIONS_RC% title=%TITLE_RC% classify=%CLASSIFY_RC% skill=%SKILL_RC% matview=%MATVIEW_RC% export=%EXPORT_RC% monitor=%MONITOR_RC%" >> "%LOG%" 2>&1
)

exit /b %FINAL_RC%
