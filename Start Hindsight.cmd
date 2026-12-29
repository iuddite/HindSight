@echo off
cd /d "%~dp0"
if exist Hindsight.exe (Hindsight.exe %*) else (py -3 run_hindsight.py %*)
if errorlevel 1 pause
