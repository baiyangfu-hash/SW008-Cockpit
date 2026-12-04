@echo off
start "" "%~dp0runtime\pythonw.exe" -I -B -X utf8 "%~dp0repair_workspace_hooks.py"
