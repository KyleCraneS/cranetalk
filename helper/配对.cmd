@chcp 65001 >nul
@echo off
rem 用平台上“添加电脑”生成的配对码，把这台电脑和平台配对。
setlocal
set "PYTHONHOME="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
set "PYTHONPATH=%~dp0app"
cd /d "%~dp0app"
echo 平台地址要带 http://，请从平台页面上完整复制，例如 http://你的服务器地址:9021
set /p "SERVER=平台地址："
set /p "CODE=配对码（8 位）："
"%~dp0runtime\python.exe" -m sph_helper pair "%SERVER%" "%CODE%"
echo.
pause
