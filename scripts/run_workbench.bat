@echo off
setlocal
pushd "%~dp0.."
set "PYTHONUTF8=1"
set "NO_PAUSE="
if /I "%~1"=="--no-pause" (
    set "NO_PAUSE=1"
    shift
)

set "ARGS="
:collect_args
if "%~1"=="" goto run_cmd
if defined ARGS (
    set "ARGS=%ARGS% "%~1""
) else (
    set "ARGS="%~1""
)
shift
goto collect_args

:run_cmd
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" -m workbench.cli %ARGS%
) else (
    uv run workbench %ARGS%
)
set "ERR=%ERRORLEVEL%"
echo.
echo [workbench exited with code %ERR%]
if not defined NO_PAUSE pause
popd
exit /b %ERR%
