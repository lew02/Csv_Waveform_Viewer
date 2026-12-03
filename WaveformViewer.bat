@echo off
rem  Waveform viewer launcher: starts a small 127.0.0.1-only service and opens an
rem  empty page; pick the CSV / BLF files inside the page. Closing this window
rem  stops the service, and the page can no longer decode BLF.
rem  Desktop shortcut: right-click this file -> Send to -> Desktop.
rem
rem  ASCII only, CRLF line endings on purpose: cmd.exe reads a .bat in the OEM
rem  code page, and UTF-8 Chinese here would garble and eat the line breaks.
setlocal
set "SCRIPT=%~dp0csv2wave.py"

rem  Prefer the DUST interpreter: it is always present on these machines and it
rem  is the one that has can / cantools for decoding BLF. Fall back to whatever
rem  python is on PATH (csv2wave.py itself is stdlib only; decoding always runs
rem  in a separate CSV2WAVE_DUST_PYTHON process anyway).
if not defined CSV2WAVE_DUST_PYTHON set "CSV2WAVE_DUST_PYTHON=E:\Automation\DUST\scripting\39\python.exe"
if exist "%CSV2WAVE_DUST_PYTHON%" (
  "%CSV2WAVE_DUST_PYTHON%" "%SCRIPT%" --empty %*
  goto :done
)
py -3 -c "" >nul 2>&1
if not errorlevel 1 (
  py -3 "%SCRIPT%" --empty %*
  goto :done
)
python -c "" >nul 2>&1
if not errorlevel 1 (
  python "%SCRIPT%" --empty %*
  goto :done
)
echo No python found: "%CSV2WAVE_DUST_PYTHON%" is missing and neither py -3 nor
echo python is on PATH. Point CSV2WAVE_DUST_PYTHON at a working interpreter.
pause

:done
endlocal
