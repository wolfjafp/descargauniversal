@echo off
setlocal
cd /d "%~dp0"
set PYTHONDONTWRITEBYTECODE=1

if exist ".\python_runtime\pythonw.exe" (
    start "" ".\python_runtime\pythonw.exe" -B "core\main.py"
    exit
)

if exist ".\python_runtime\python.exe" (
    start "" ".\python_runtime\python.exe" -B "core\main.py"
    exit
)

where pythonw >nul 2>nul
if %ERRORLEVEL% equ 0 (
    start "" pythonw -B "core\main.py"
    exit
)

where python >nul 2>nul
if %ERRORLEVEL% equ 0 (
    start "" python -B "core\main.py"
    exit
)

echo.
echo =======================================================
echo   [ERROR] No se encontro el entorno portatil de Python
echo   Asegurate de descomprimir todo el paquete completo.
echo =======================================================
echo.
pause
