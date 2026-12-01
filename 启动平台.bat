@echo off
chcp 65001 >nul
title 视频号评论助手
cd /d "%~dp0"
echo 正在启动视频号评论助手，浏览器会自动打开。
echo 用的时候不要关这个窗口；关掉它，自动回复就停了。
echo.
uv run sph-reply web
echo.
pause
