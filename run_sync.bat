@echo off
REM Double-click to sync Akahu transactions to your budget.
cd /d "%~dp0"

REM UTF-8 so the emoji render; restored before exit. ESC enables colour.
for /f "tokens=2 delims=:." %%c in ('chcp') do set "ORIGINAL_CP=%%c"
chcp 65001 >nul
for /f %%e in ('echo prompt $E ^| cmd') do set "ESC=%%e"
set "GREEN=%ESC%[42;30m"
set "RED=%ESC%[41;97m"
set "RESET=%ESC%[0m"

if not exist ".venv\Scripts\python.exe" (
    echo ERROR: Virtual environment not found in %~dp0.venv
    echo Create it with: python -m venv .venv  then  .venv\Scripts\pip install -r requirements.txt
    set "EXIT_CODE=1"
    goto :finish
)

if not exist "akahu_budget_mapping.json" (
    echo ERROR: akahu_budget_mapping.json not found. Refusing to sync - without it
    echo the sync would re-import transactions going back to 2024.
    set "EXIT_CODE=1"
    goto :finish
)

".venv\Scripts\python.exe" sync_cli.py
if errorlevel 1 goto :fail

echo.
echo %GREEN%                                                           %RESET%
echo %GREEN%   🎉💰  SYNC SUCCESSFUL!  Your budget is up to date  ✅   %RESET%
echo %GREEN%                                                           %RESET%
echo.
echo   👀  Go review the new transactions in YNAB.
echo.
set "EXIT_CODE=0"
goto :finish

:fail
echo.
echo %RED%                                                         %RESET%
echo %RED%   🚨❌  SYNC FAILED  -  your budget is NOT up to date   %RESET%
echo %RED%                                                         %RESET%
echo.
echo   🔍  See the messages above, and the end of app.log
echo.
set "EXIT_CODE=1"

:finish
if defined ORIGINAL_CP chcp %ORIGINAL_CP% >nul
pause
exit /b %EXIT_CODE%
