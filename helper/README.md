# 视频号评论小助手（开发说明）

运行在使用者自己 Windows 电脑上的小程序，与电脑版微信 4.1.x 搭配：进程内 mitmproxy（local 模式只拦 `WeChatAppEx.exe`）把脚本注入视频号页面，按平台派的任务读博主视频、发评论并回读核对。平台端见项目根目录的设计文档。

给使用者看的说明在 [`docs/小助手使用说明.md`](../docs/小助手使用说明.md)（打包时会生成包里的 `使用说明.txt`）。

## 开发命令

```powershell
cd helper
uv sync                                  # 装依赖
uv run --no-sync pytest -q               # 跑测试（不连网、不连真实微信）
```

- 命令行：`python -m sph_helper check | probe | pair <平台地址> <配对码> | run`。`probe` 和 `run` 需要管理员权限（mitmproxy local 模式要装载 WinDivert 驱动）。
- 本机数据（令牌、`helper.json`、`sent.json`、探查记录、日志）都在 `%LOCALAPPDATA%\sph-helper\`，不在项目里。
- 公开版不带打包脚本；需要分发时可以自己用 uv 管理的 CPython 3.12 + `uv.lock` 里的非 dev 依赖做安装包。小助手不经过服务器分发，平台本身也不包含 `helper/`。
- `.cmd` 模板必须是 UTF-8（无 BOM）且第一行是 `@chcp 65001 >nul`，否则中文提示在 cmd 里会乱码。

## 探查（开发用）

只读，不发任何评论，记录下来的内容只有数据结构（字段名、长度、类型），不含昵称、评论等原文。

1. 安装电脑版微信（个人版，4.1.x）并登录。
2. `cd helper` 后执行 `uv sync`。
3. 首次生成证书：在管理员 PowerShell 里执行 `uv run mitmdump`，看到启动信息后按 Ctrl+C，会在 `%USERPROFILE%\.mitmproxy\` 下生成 `mitmproxy-ca-cert.cer`。
4. 安装证书（由你自己执行，小助手不会替你改系统设置）：

   ```powershell
   certutil -addstore root "$env:USERPROFILE\.mitmproxy\mitmproxy-ca-cert.cer"
   ```

   不用时卸载：

   ```powershell
   certutil -delstore root mitmproxy
   ```

5. 检查环境：`uv run python -m sph_helper check`，逐项显示「通过/未通过」和处理办法，不改任何设置。
6. 用管理员 PowerShell 运行：`uv run python -m sph_helper probe`。
7. 在电脑微信里打开视频号、一个博主主页、一个视频的评论区（已经打开的页面要刷新一次），看完按 Ctrl+C。
8. 探查文件在 `%LOCALAPPDATA%\sph-helper\probe-日期时间.jsonl`。

这是使用者自己电脑上的操作；可能触发微信风控，请自行评估。
