@echo off
setlocal
cd /d "%~dp0"

echo ===================================================
echo  Generando Copia de Seguridad Completa de Sandia
echo ===================================================

set "PYTHON_BIN=%~dp0venv\Scripts\python.exe"
if not exist "%PYTHON_BIN%" (
    set "PYTHON_BIN=python"
)

"%PYTHON_BIN%" -m flask --app app.py backup completo --incluir-env
set "CODIGO=%ERRORLEVEL%"

echo.
if %CODIGO% EQU 0 (
    echo Backup guardado en la carpeta: %~dp0backups
) else (
    echo Ocurrio un error al generar el backup. Codigo: %CODIGO%
)
echo ===================================================

if /I NOT "%~1"=="--sin-pausa" pause
exit /b %CODIGO%
