@echo off
echo Starting bot 1.50...
echo.

:: Change to the directory where this .bat file is located
cd /d "%~dp0"

:: Run your script using the portable python.exe
:: Replace WPy64-31380 with your EXACT WinPython subfolder name
WPy64-31380\python\python.exe bot.py

echo.
echo Extraction complete! Press any key to close...
pause