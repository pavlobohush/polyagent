@echo off
chcp 65001 >nul
title polyagent market
cd /d "%~dp0"
:loop
"%~dp0.venv\Scripts\python.exe" "%~dp0run.py" market --with-news %*
if %errorlevel% geq 3 goto stop
echo [%date% %time%] сканер завершился с кодом %errorlevel%, перезапуск через 10 с
timeout /t 10 /nobreak >nul
goto loop
:stop
echo Сканер не запустился - причина выше (порт занят или ошибка настроек). Закрой это окно.
pause
