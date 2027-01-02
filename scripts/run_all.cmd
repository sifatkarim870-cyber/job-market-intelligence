@echo off
REM ============================================================================
REM Phase 6.1: run_all.cmd - the full daily automation spine.
REM
REM   sync -> DQ -> metrics -> docs figures -> backup -> health summary -> alert
REM
REM Stages are separate so one failure is recorded, not swallowed: each stage's
REM exit code is captured and the worst rc is returned (the lesson from the
REM 2026-10-13 silent 401 that run_corpus_sync.cmd documents). The per-stage rc
REM table is written to reports/daily_health_<date>.json by
REM scripts/daily_health_summary.py, and a non-zero stage triggers
REM scripts/notify_sync_failure.py (best-effort alert).
REM
REM Usage:
REM   scripts\run_all.cmd              full run (includes the corpus sync spine)
REM   scripts\run_all.cmd nosync       skip the sync spine (manual/daily re-run)
REM
REM The scheduled task currently points at run_corpus_sync.cmd; switching it to
REM run_all.cmd adds DQ/metrics/backup/health after the sync. When wired, run
REM the daily task with "nosync" standing alone is NOT what you want - keep the
REM two-step task or point it here without nosync. See docs/AUTOMATION_MASTER_PLAN.md.
REM ============================================================================

setlocal enabledelayedexpansion
set "REPO=D:\Research_Project\JobMarketAnalysisPlatform\DataBase\job-market-intel"
set "LOGDIR=%REPO%\logs"
set "RUNLOG=%LOGDIR%\run_all.log"
if not exist "%LOGDIR%" mkdir "%LOGDIR%"

REM rc for every stage; unknown is treated as not-run
set "SYNC_RC=0"
set "DQ_RC=0"
set "METRICS_RC=0"
set "BACKUP_RC=0"
set "HEALTH_RC=0"
set "ALERT_RC=0"
set "SYNC_RAN=0"

echo [run_all] started %date% %time% >> "%RUNLOG%"

REM ---- stage 1: corpus sync spine (pull/parity/merge/enrich/export/monitor) ----
if "%1"=="nosync" (
  echo [run_all] skipping sync spine (nosync)
) else (
  echo [run_all] running corpus sync spine...
  call "%REPO%\scripts\run_corpus_sync.cmd"
  set "SYNC_RC=!ERRORLEVEL!"
  set "SYNC_RAN=1"
)

REM ---- stage 2: DQ scorecard ----
echo [run_all] DQ scorecard...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\publish_dq_scorecard.py" >> "%RUNLOG%" 2>&1
if errorlevel 1 set "DQ_RC=!ERRORLEVEL!"

REM ---- stage 3: metrics (README/card/runbook figures; nothing hand-maintained) ----
echo [run_all] metrics...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\publish_metrics.py" --output "%REPO%\reports\current_metrics.md" >> "%RUNLOG%" 2>&1
if errorlevel 1 set "METRICS_RC=!ERRORLEVEL!"

REM ---- stage 4: automated backup (pg_dump -Fc + checksum + retention) ----
echo [run_all] backup...
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\backup_database.py" >> "%RUNLOG%" 2>&1
if errorlevel 1 set "BACKUP_RC=!ERRORLEVEL!"

REM ---- stage 5: health summary ----
"%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\daily_health_summary.py" --sync %SYNC_RC% --dq %DQ_RC% --metrics %METRICS_RC% --backup %BACKUP_RC%
set "HEALTH_RC=!ERRORLEVEL!"

REM ---- worst rc + alert ----
set "WORST=0"
for %%R in (%SYNC_RC% %DQ_RC% %METRICS_RC% %BACKUP_RC% %HEALTH_RC%) do if %%R GTR %WORST% set "WORST=%%R"

if %WORST% NEQ 0 (
  echo [run_all] FAILING rc=%WORST%, alerting...
  "%REPO%\.venv\Scripts\python.exe" "%REPO%\scripts\notify_sync_failure.py" --rc %WORST% --stage run_all --rc-by-stage "sync=%SYNC_RC% dq=%DQ_RC% metrics=%METRICS_RC% backup=%BACKUP_RC%" >> "%RUNLOG%" 2>&1
  set "ALERT_RC=!ERRORLEVEL!"
)

echo [run_all] done rc=%WORST% (sync=%SYNC_RC% dq=%DQ_RC% metrics=%METRICS_RC% backup=%BACKUP_RC% health=%HEALTH_RC% alert=%ALERT_RC%) >> "%RUNLOG%"
exit /b %WORST%