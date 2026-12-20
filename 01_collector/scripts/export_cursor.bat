@echo off
setlocal
set PYTHONIOENCODING=utf-8
set PYTHONPATH=%~dp0..\Cursor
python "%~dp0export_cursor.py" %*
