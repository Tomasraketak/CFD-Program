@echo off
rem  AeroThermalStudio - create a Desktop shortcut with the application icon.
setlocal
set "ATS_ROOT=%~dp0"
if "%ATS_ROOT:~-1%"=="\" set "ATS_ROOT=%ATS_ROOT:~0,-1%"

powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut(([Environment]::GetFolderPath('Desktop'))+'\AeroThermalStudio.lnk'); $s.TargetPath='%ATS_ROOT%\AeroThermalStudio.bat'; $s.WorkingDirectory='%ATS_ROOT%'; $s.IconLocation='%ATS_ROOT%\assets\AeroThermalStudio.ico,0'; $s.Description='AeroThermalStudio'; $s.Save()"
if %ERRORLEVEL%==0 (
    echo Desktop shortcut created: AeroThermalStudio.lnk
    rem Windows keeps showing a cached blank icon until its icon cache is told.
    ie4uinit.exe -show >nul 2>&1
) else (
    echo Failed to create desktop shortcut.
    pause
    exit /b 1
)
