@echo off
setlocal
set PYTHONIOENCODING=utf-8
python "%~dp0export_codex.py" %*
