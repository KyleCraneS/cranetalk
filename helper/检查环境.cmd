@chcp 65001 >nul
@echo off
rem 检查运行环境（只读）。第一次运行时会在本机生成 mitmproxy 证书文件，但不会把证书装进系统。
setlocal
set "PYTHONHOME="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
set "PYTHONPATH=%~dp0app"
cd /d "%~dp0app"
if not exist "%USERPROFILE%\.mitmproxy\mitmproxy-ca-cert.cer" echo 正在生成证书文件（只生成文件，不装进系统）…… & "%~dp0runtime\python.exe" -c "import pathlib; from mitmproxy.certs import CertStore; CertStore.from_store(pathlib.Path.home() / '.mitmproxy', 'mitmproxy', 2048)"
"%~dp0runtime\python.exe" -m sph_helper check
echo.
echo 直接双击运行时，“管理员权限”一项显示未通过是正常的：启动小助手.cmd 会自动提权。
pause
