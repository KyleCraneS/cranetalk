@chcp 65001 >nul
@echo off
rem 卸载证书：把小助手装进系统的 mitmproxy 证书删掉。自动请求管理员权限。
setlocal
set "ADMIN=1"
fltmc >nul 2>&1 || set "ADMIN=0"
set "SELF=%~f0"
set "SELF=%SELF:'=''%"
if "%ADMIN%"=="0" if not "%~1"=="elevated" echo 需要管理员权限，正在请求提权，请在弹出的窗口里点“是”。 & powershell -NoProfile -Command "Start-Process -FilePath '%SELF%' -ArgumentList 'elevated' -Verb RunAs -ErrorAction Stop" && exit /b 0
if "%ADMIN%"=="0" echo 没有拿到管理员权限，证书没有卸载。请重新双击，并在弹出的窗口里点“是”。 & pause & exit /b 1
echo 请先关掉“启动小助手”那个窗口，否则小助手还会继续拦截视频号，证书删掉后视频号会打不开。
echo 已经关掉了，请按任意键继续。
pause >nul
echo 正在从系统里删除 mitmproxy 证书……
certutil -delstore root mitmproxy
if errorlevel 1 echo 没有删掉：可能证书本来就没装，或者上面有报错。 & pause & exit /b 1
echo.
echo 证书已卸载。需要时可以删除文件夹 %USERPROFILE%\.mitmproxy。
pause
