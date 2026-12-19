@echo off
setlocal
pushd "%~dp0" || exit /b 1
set "PYTHONDONTWRITEBYTECODE=1"

if not exist "%CD%\core\main.py" (
    echo.
    echo =======================================================
    echo   [ERROR] No se encontro core\main.py
    echo   Asegurate de descomprimir todo el paquete completo.
    echo =======================================================
    echo.
    popd
    pause
    exit /b 1
)

if exist "%CD%\python_runtime\pythonw.exe" (
    start "" "%CD%\python_runtime\pythonw.exe" -B "%CD%\core\main.py"
    popd
    exit /b 0
)

if exist "%CD%\python_runtime\python.exe" (
    start "" "%CD%\python_runtime\python.exe" -B "%CD%\core\main.py"
    popd
    exit /b 0
)

for %%P in (pythonw.exe python.exe) do (
    for /f "delims=" %%I in ('where "%%P" 2^>nul') do (
        echo "%%~fI" | findstr /i "\\Microsoft\\WindowsApps\\" >nul
        if errorlevel 1 (
            if /i not "%%~dpI"=="%CD%\" (
                start "" "%%~fI" -B "%CD%\core\main.py"
                popd
                exit /b 0
            )
        )
    )
)

echo.
echo =======================================================
echo   [ERROR] No se encontro el entorno portatil de Python
echo   Asegurate de descomprimir todo el paquete completo.
echo =======================================================
echo.
popd
pause
exit /b 1
