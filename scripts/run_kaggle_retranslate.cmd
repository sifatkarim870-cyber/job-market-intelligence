@echo off
REM Wrapper for the re-translation drain watchdog scheduled task.
REM
REM The defect-targeted backfill is larger than the kernel's 9-hour TIME_CAP_S,
REM so it needs a fresh push per window: the kernel trims requests/retranslate.parquet
REM after each successful run and leaves the unreached keys queued. This task runs
REM every 30 minutes; `kaggle_watchdog_local.py --drain-retranslate` pushes only when
REM that file still exists, no run is in flight, and a minimum gap has passed. It
REM stops being useful (a harmless no-op) once the queue is drained.
REM
REM Two limits make this wrapper necessary rather than convenient, exactly as for
REM run_kaggle_translation.cmd:
REM   * schtasks /tr accepts at most 261 characters, and the full python +
REM     script + flags + log-redirect command exceeds that.
REM   * Task Scheduler has no native log redirection.
REM `kaggle` is deliberately NOT a project dependency, so `uv run --with kaggle
REM --with six` supplies it at run time. uv is invoked by absolute path because a
REM scheduled task starts with a minimal PATH that omits %USERPROFILE%\.local\bin.
REM Kaggle's API blocks datacenter IPs, so this MUST run from the laptop's
REM residential connection -- not from CI.

setlocal

set "REPO=D:\Research_Project\JobMarketAnalysisPlatform\DataBase\job-market-intel"
set "LOGDIR=%REPO%\kaggle_translation_logs"
set "UV=C:\Users\Sifat\.local\bin\uv.exe"

if not exist "%LOGDIR%" mkdir "%LOGDIR%"
if not exist "%UV%" (
    >> "%LOGDIR%\kaggle_retranslate.log" echo [%DATE% %TIME%] uv not found at "%UV%"
    exit /b 1
)

cd /d "%REPO%"
"%UV%" run --with kaggle --with six python "%REPO%\scripts\kaggle_watchdog_local.py" --drain-retranslate --max-pushes 50 >> "%LOGDIR%\kaggle_retranslate.log" 2>&1
REM Auto-sync newly finished translations into PostgreSQL
"%UV%" run python "%REPO%\scripts\apply_translations.py" --batch 2000 >> "%LOGDIR%\kaggle_retranslate.log" 2>&1
exit /b %ERRORLEVEL%

