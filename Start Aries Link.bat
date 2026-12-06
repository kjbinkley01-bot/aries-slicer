@echo off
title Aries Link
cd /d "%~dp0"
where py >nul 2>nul
if %errorlevel%==0 (
  py -3 aries_link.py %*
  goto done
)
where python >nul 2>nul
if %errorlevel%==0 (
  python aries_link.py %*
  goto done
)
echo.
echo Python 3 is needed and was not found.
echo Install it from https://www.python.org/downloads/ and tick "Add python.exe to PATH",
echo then double-click this file again.
start "" https://www.python.org/downloads/
:done
echo.
pause
