@echo off
setlocal
set "SCRIPT_DIR=%~dp0"
set "REPORT=%SCRIPT_DIR%Bionic_Model_Tuner_Last_Apply.txt"
set "CONFIRM="
set /p "CONFIRM=Press ENTER to run APPLY for verified local models; type anything to cancel: "
if defined CONFIRM (echo Apply cancelled. No settings changed.& pause& exit /b 0)
if not defined BIONIC_LMSTUDIO_HOME set "BIONIC_LMSTUDIO_HOME=%USERPROFILE%\.lmstudio"
if exist "%BIONIC_LMSTUDIO_HOME%\apps\bionic\.internal\http-server.json" set "LMS_API_SERVER_INFO_PATH=%BIONIC_LMSTUDIO_HOME%\apps\bionic\.internal\http-server.json"
where py >nul 2>nul
if errorlevel 1 (set "PYTHON=python") else (set "PYTHON=py -3")
%PYTHON% "%SCRIPT_DIR%bionic_model_tuner_windows.py" --profile windows --apply --confirm APPLY %* > "%REPORT%" 2>&1
set "RESULT=%ERRORLEVEL%"
type "%REPORT%"
if not "%RESULT%"=="0" echo Apply failed with exit code %RESULT%.
pause
exit /b %RESULT%
