@echo off
rem 启动 Tesseract 版后端
setlocal
cd /d "%~dp0\.."

if exist "venv\Scripts\activate.bat" (
    call venv\Scripts\activate.bat
)

python bid_analysis_tesseract.py
