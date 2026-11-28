@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0"

echo ============================================
echo  Диагностика token-agent (АРШИН)
echo ============================================
echo.

set "PYEXE="
set "PYARGS="

rem 1. Python из PATH (проверяем каждый кандидат: заглушка Microsoft Store не считается)
where python >nul 2>nul
if not errorlevel 1 (
    for /f "delims=" %%P in ('where python') do (
        if not defined PYEXE (
            "%%P" -c "import sys" >nul 2>nul
            if not errorlevel 1 set "PYEXE=%%P"
        )
    )
)

rem 2. Лаунчер py -3
if not defined PYEXE (
    where py >nul 2>nul
    if not errorlevel 1 (
        py -3 -c "import sys" >nul 2>nul
        if not errorlevel 1 (
            set "PYEXE=py"
            set "PYARGS=-3"
        )
    )
)

rem 3. Портативный Python рядом с папкой диагностики (старый пакет)
if not defined PYEXE if exist "%~dp0..\python.exe" set "PYEXE=%~dp0..\python.exe"
if not defined PYEXE if exist "%~dp0..\..\python.exe" set "PYEXE=%~dp0..\..\python.exe"
if not defined PYEXE if exist "%~dp0python.exe" set "PYEXE=%~dp0python.exe"

rem 4. Типовые места установки Python
if not defined PYEXE (
    for /d %%D in ("%LOCALAPPDATA%\Programs\Python\Python*") do (
        if not defined PYEXE if exist "%%D\python.exe" set "PYEXE=%%D\python.exe"
    )
)
if not defined PYEXE (
    for /d %%D in ("C:\Program Files\Python*") do (
        if not defined PYEXE if exist "%%D\python.exe" set "PYEXE=%%D\python.exe"
    )
)
if not defined PYEXE if exist "C:\Program Files\PostgreSQL\17\pgAdmin 4\python\python.exe" (
    set "PYEXE=C:\Program Files\PostgreSQL\17\pgAdmin 4\python\python.exe"
)

if not defined PYEXE (
    echo [FAIL] Python не найден.
    echo.
    echo Установите Python с https://python.org/downloads/ ^(галочка "Add Python to PATH"^)
    echo или запустите диагностику вручную:
    echo    python diagnose.py --agent-dir "C:\путь\к\token-agent"
    echo.
    pause
    exit /b 1
)

echo [INFO] Python: "%PYEXE%" %PYARGS%
echo.

"%PYEXE%" %PYARGS% "%~dp0diagnose.py" --agent-dir "%~dp0.." %*
set "RC=%ERRORLEVEL%"

echo.
echo ============================================
if "%RC%"=="0" (
    echo  Готово. Отправьте отчёт из папки diagnostics.
) else (
    echo  Найдены проблемы. Смотрите раздел "ВЫВОДЫ" выше.
)
echo ============================================
pause
exit /b %RC%
