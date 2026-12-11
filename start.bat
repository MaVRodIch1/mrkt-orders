@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title mrkt_orders

rem --- 1. Python 3.10+ ---
set "PY="
py -3 -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && set "PY=py -3"
if not defined PY python -c "import sys; sys.exit(sys.version_info < (3, 10))" >nul 2>&1 && set "PY=python"
if defined PY goto havepy

echo.
echo Не найден Python 3.10 или новее.
where winget >nul 2>&1 || goto nopy
choice /C YN /M "Установить Python 3.12 автоматически через winget"
if errorlevel 2 goto nopy
winget install -e --id Python.Python.3.12 --accept-source-agreements --accept-package-agreements
echo.
echo Python установлен. Закрой это окно и запусти start.bat ещё раз.
pause
exit /b 0

:nopy
echo Скачай Python с https://www.python.org/downloads/ и при установке
echo обязательно поставь галочку "Add python.exe to PATH". Потом запусти start.bat снова.
pause
exit /b 1

:havepy
rem --- 2. Виртуальное окружение и зависимости ---
if not exist ".venv\Scripts\python.exe" (
    echo Создаю окружение .venv ...
    %PY% -m venv .venv || goto fail
)
fc /b requirements.txt .venv\requirements.installed >nul 2>&1
if errorlevel 1 (
    echo Устанавливаю зависимости ...
    ".venv\Scripts\python.exe" -m pip install --disable-pip-version-check -q -r requirements.txt || goto fail
    copy /y requirements.txt .venv\requirements.installed >nul
)

rem --- 3. Запуск: без аргументов откроется меню ---
".venv\Scripts\python.exe" -m mrkt_orders %*
echo.
pause
exit /b 0

:fail
echo.
echo Что-то пошло не так при установке — текст ошибки выше.
pause
exit /b 1
