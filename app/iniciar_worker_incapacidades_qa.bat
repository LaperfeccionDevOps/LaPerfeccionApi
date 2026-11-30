
@echo off
setlocal

cd /d "C:\Users\D SOFTWARE\OneDrive\Desktop\repogit\LaPerfeccionApi\app" || exit /b 1

REM CONFIGURACION EXCLUSIVA INCAPACIDADES QA
set "GOOGLE_SHEETS_INCAPACIDADES_ID=1mDL9bH-l4PxtZRWRykJHR18kKUIsEChK-g7JzZGLWVc"
set "GOOGLE_SHEETS_INCAPACIDADES_WORKER_HABILITADO=true"
set "INCAPACIDADES_DB_ESPERADA=LA_PERFECCION_QA"
set "INCAPACIDADES_SHEET_ESPERADO=1mDL9bH-l4PxtZRWRykJHR18kKUIsEChK-g7JzZGLWVc"

REM DIRECTORIO INDEPENDIENTE DE LOGS
if not exist "logs_incapacidades" mkdir "logs_incapacidades"

REM EJECUCION AUTOMATICA DEL WORKER
"C:\Python314\python.exe" -u -m utilidades.cola_incapacidades_service --continuo --intervalo 30 >> "logs_incapacidades\worker_qa.log" 2>&1

exit /b %ERRORLEVEL%
