@echo off
rem 一键安装脚本 (Windows)
rem 用法:
rem   scripts\install.bat            交互式选择 OCR 引擎
rem   scripts\install.bat paddle     直接安装 PaddleOCR 版
rem   scripts\install.bat tesseract  直接安装 Tesseract 版

setlocal
cd /d "%~dp0\.."

set "PY=python"

set "ENGINE=%~1"
if "%ENGINE%"=="" (
    echo.
    echo Please choose an OCR engine:
    echo   1^) PaddleOCR  - recommended, GPU acceleration, higher Chinese accuracy
    echo   2^) Tesseract  - lightweight, CPU only, simpler install
    set /p "choice=Enter [1-2]: "
    if "!choice!"=="1" set "ENGINE=paddle"
    if "!choice!"=="2" set "ENGINE=tesseract"
)

if "%ENGINE%"=="" (
    echo Invalid option.
    exit /b 1
)
if not "%ENGINE%"=="paddle" if not "%ENGINE%"=="tesseract" (
    echo Invalid engine: %ENGINE%
    exit /b 1
)

if not exist "venv" (
    echo [1/3] Creating virtualenv venv ...
    %PY% -m venv venv || goto :err
)

call venv\Scripts\activate.bat || goto :err

echo [2/3] Upgrading pip ...
python -m pip install --upgrade pip || goto :err

echo [3/3] Installing %ENGINE% dependencies ...
pip install -r "requirements-%ENGINE%.txt" || goto :err

echo.
echo ============================================================
echo  Python deps installed. Please ensure these binaries exist:
echo.
echo    - poppler (pdftoppm.exe must be on PATH)
echo        Download: https://github.com/oschwartz10612/poppler-windows/releases
echo.
if /i "%ENGINE%"=="tesseract" (
    echo    - Tesseract OCR + Chinese language pack
    echo        Download: https://github.com/UB-Mannheim/tesseract/wiki
    echo        Tick "Chinese - Simplified" during install.
    echo.
)
echo  Start the server:
echo        scripts\run_%ENGINE%.bat
echo.
echo  Don't forget to edit bid_analysis_%ENGINE%.py and set:
echo        MYSQL_CONFIG  ^(host/user/password/database^)
echo        AI_CONFIG     ^(api_key^)
echo ============================================================
goto :eof

:err
echo Install failed. See messages above.
exit /b 1
