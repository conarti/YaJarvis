@echo off
setlocal
cd /d "%LOCALAPPDATA%\YaJarvis-PC" || exit /b 1
start "" "%LOCALAPPDATA%\YaJarvis-PC\.venv\Scripts\pythonw.exe" "%LOCALAPPDATA%\YaJarvis-PC\service.py"
