@echo off
chcp 65001 >nul
echo ==========================================
echo RAC Speed Logger - 构建脚本
echo ==========================================
echo.

:: 检查 Python 是否安装
python --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 未检测到 Python，请先安装 Python 3.8 或更高版本
    pause
    exit /b 1
)

echo [1/4] 检测到 Python 版本:
python --version
echo.

:: 创建虚拟环境（如果不存在）
if not exist "venv" (
    echo [2/4] 创建虚拟环境...
    python -m venv venv
) else (
    echo [2/4] 虚拟环境已存在
)

:: 激活虚拟环境
echo [3/4] 激活虚拟环境并安装依赖...
call venv\Scripts\activate.bat

:: 升级 pip
python -m pip install --upgrade pip

:: 安装依赖
echo 安装依赖包...
pip install -r requirements.txt

:: 打包应用
echo.
echo [4/4] 打包应用程序...
pyinstaller --clean --onefile --windowed --name "RAC_Speed_Logger" --icon "CAR_converted.ico" --hidden-import PyQt6.sip --hidden-import pyqtgraph --hidden-import numpy main.py

if errorlevel 1 (
    echo.
    echo [错误] 打包失败！
    pause
    exit /b 1
)

echo.
echo ==========================================
echo 构建成功！
echo 可执行文件位于: dist\RAC_Speed_Logger.exe
echo ==========================================
pause
