@chcp 65001 >nul
@echo off
rem 视频号评论小助手：自动请求管理员权限，然后在本窗口里运行。关掉本窗口就停止。
setlocal
set "ADMIN=1"
fltmc >nul 2>&1 || set "ADMIN=0"
set "SELF=%~f0"
set "SELF=%SELF:'=''%"
if "%ADMIN%"=="0" if not "%~1"=="elevated" echo 需要管理员权限，正在请求提权，请在弹出的窗口里点“是”。 & powershell -NoProfile -Command "Start-Process -FilePath '%SELF%' -ArgumentList 'elevated' -Verb RunAs -ErrorAction Stop" && exit /b 0
if "%ADMIN%"=="0" echo 没有拿到管理员权限，小助手没有启动。请重新双击，并在弹出的窗口里点“是”。 & pause & exit /b 1
set "PYTHONHOME="
set "PYTHONNOUSERSITE=1"
set "PYTHONUTF8=1"
set "PYTHONPATH=%~dp0app"
cd /d "%~dp0app"
echo 视频号评论小助手（关掉这个窗口就会停止）
"%~dp0runtime\python.exe" -m sph_helper run
echo.
echo 小助手已经停止。上面是停止的原因；看完后按任意键关闭窗口。
pause
