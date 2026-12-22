
@echo off
setlocal

REM UBICACION AUTOMATICA DE LA CARPETA APP
cd /d "%~dp0" || exit /b 1

REM VALIDACION DEL ARCHIVO DE CONFIGURACION
if not exist ".env" (
    echo ERROR: No se encontro el archivo .env
    exit /b 1
)

REM DIRECTORIO INDEPENDIENTE DE LOGS
if not exist "logs_incapacidades" mkdir "logs_incapacidades"

REM EJECUCION AUTOMATICA DEL WORKER
"..\entorno_venv\Scripts\python.exe" -u -m utilidades.cola_incapacidades_service --continuo --intervalo 30 >> "logs_incapacidades\worker.log" 2>&1

exit /b %ERRORLEVEL%
