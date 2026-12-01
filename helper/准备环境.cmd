@chcp 65001 >nul
@echo off
rem 准备环境：把本机生成的 mitmproxy 证书装进系统信任，装完显示检查结果。自动请求管理员权限。
setlocal
set "ADMIN=1"
fltmc >nul 2>&1 || set "ADMIN=0"
set "SELF=%~f0"
set "SELF=%SELF:'=''%"
set "PYTHONHOME="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
set "PYTHONPATH=%~dp0app"
cd /d "%~dp0app"
echo 准备环境：这一步会把小助手在本机生成的证书装进 Windows 的“受信任的根证书颁发机构”。
echo 小助手靠这张证书读取电脑微信视频号页面的通信，不装就无法工作。
echo 证书的私钥只保存在本机 %USERPROFILE%\.mitmproxy\ 下，不会上传到平台或任何地方。
echo 以后不用小助手了，双击“卸载证书.cmd”就能把它从系统里删掉。
echo.
if "%ADMIN%"=="0" if not "%~1"=="elevated" if not exist "%USERPROFILE%\.mitmproxy\mitmproxy-ca-cert.cer" echo 正在生成证书文件（只生成文件，还没装进系统）…… & "%~dp0runtime\python.exe" -c "import pathlib; from mitmproxy.certs import CertStore; CertStore.from_store(pathlib.Path.home() / '.mitmproxy', 'mitmproxy', 2048)"
if "%ADMIN%"=="0" if not "%~1"=="elevated" echo 需要管理员权限，正在请求提权，请在弹出的窗口里点“是”。 & powershell -NoProfile -Command "Start-Process -FilePath '%SELF%' -ArgumentList 'elevated' -Verb RunAs -ErrorAction Stop" && exit /b 0
if "%ADMIN%"=="0" echo 没有拿到管理员权限，证书没有安装。请重新双击，并在弹出的窗口里点“是”。 & pause & exit /b 1
if not exist "%USERPROFILE%\.mitmproxy\mitmproxy-ca-cert.cer" if "%~1"=="elevated" echo 在当前 Windows 账户（%USERPROFILE%）下找不到证书文件，可能提权时用了另一个管理员账户。请用你自己的 Windows 账户提权，证书没有安装。 & pause & exit /b 1
if not exist "%USERPROFILE%\.mitmproxy\mitmproxy-ca-cert.cer" echo 正在生成证书文件…… & "%~dp0runtime\python.exe" -c "import pathlib; from mitmproxy.certs import CertStore; CertStore.from_store(pathlib.Path.home() / '.mitmproxy', 'mitmproxy', 2048)"
if not exist "%USERPROFILE%\.mitmproxy\mitmproxy-ca-cert.cer" echo 证书文件生成失败，证书没有安装。请把上面的报错发给管理员。 & pause & exit /b 1
echo 正在安装证书……
certutil -addstore root "%USERPROFILE%\.mitmproxy\mitmproxy-ca-cert.cer"
if errorlevel 1 echo 证书安装失败，请把上面的报错发给管理员。 & pause & exit /b 1
echo.
echo 证书已安装。下面是环境检查结果：
"%~dp0runtime\python.exe" -m sph_helper check
echo.
echo 看完后按任意键关闭窗口。已经在运行的小助手会自动开始工作；没运行的话，再双击“启动小助手.cmd”。
pause
