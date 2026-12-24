@echo off
rem  AeroThermalStudio - connect Claude Desktop and Claude Code to this program.
rem
rem  Run once, after Setup.bat, and again if the folder is moved.
title AeroThermalStudio - Connect Claude
set "ATS_MODE=--connect-claude"
set "ATS_ARGS=%*"
call "%~dp0_launcher.cmd"
if not errorlevel 1 pause
