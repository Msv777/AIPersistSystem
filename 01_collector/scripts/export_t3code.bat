@echo off
setlocal
set PYTHONIOENCODING=utf-8
set PYTHONDONTWRITEBYTECODE=1
python "%~dp0export_t3code.py" %*
