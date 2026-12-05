@echo off
echo ========================================
echo   yajubot Git Deploy (No Service Start)
echo ========================================
echo.

uv run python deploy_git.py --no-start
if errorlevel 1 (
    echo.
    echo [ERROR] Deploy failed.
    pause
    exit /b 1
)

echo.
echo ========================================
echo   Deploy completed (service not started)!
echo ========================================
pause
