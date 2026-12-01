@echo off
rem Windows: double-click to open the Extension Sharer GUI (needs Python 3.8+ with tkinter).
rem macOS/Linux users: use run.sh or "Extension Sharer.command" instead.
where pythonw >nul 2>nul && (start "" pythonw "%~dp0ext_sharer.py" & exit /b)
where pyw >nul 2>nul && (start "" pyw "%~dp0ext_sharer.py" & exit /b)
where python >nul 2>nul || (echo Python 3.8+ was not found. Get it from https://www.python.org/downloads/ & pause & exit /b 1)
python "%~dp0ext_sharer.py"
if errorlevel 1 pause
