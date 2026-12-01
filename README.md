# CraneTalk 多平台评论助手

CraneTalk 是一个自己部署的网页平台，帮运营团队集中管理多个短视频／社区平台账号的评论：拉取新评论、用 AI 拟写回复、人工审核或按节奏自动发送，并支持「评论博主」功能（在别的博主的新作品下发评论）。

支持的平台：

| 平台 | 代码 | 登录方式 |
|---|---|---|
| 微信视频号 | `channels` | 扫码（纯 HTTP） |
| 抖音 | `douyin` | 扫码（服务器上的无头浏览器，可能要短信验证） |
| 快手 | `kuaishou` | 扫码（无头浏览器） |
| 小红书 | `xiaohongshu` | 扫码（无头浏览器） |
| B站 | `bilibili` | 扫码（无头浏览器） |
| 小黑盒 | `heybox` | 扫码（无头浏览器） |

默认只开放视频号；其他平台在 `config.toml` 的 `[platforms] enabled` 里打开（见下文）。

## 主要功能

- **多账号、多用户**：平台用户用邀请码注册、用户名密码登录；管理员管理用户和邀请码。每个平台账号有负责人、运营人、分组、备注，成员只看得到自己负责或运营的号。
- **评论管理**：定时同步各号作品下的新评论（含楼中楼，视平台而定），按状态分「待确认／已发／已忽略／转人工」，可批量确认、改写、忽略、导出 CSV。
- **AI 写回复**：接 OpenAI 兼容接口（DeepSeek、豆包、Ollama、vLLM 等）或 Anthropic；可设人设、字数上限、禁用词、快捷回复和话术模板，带「去 AI 味」的改写规则。没有 AI 时从兜底模板里挑。
- **发送模式**：`review`（人工确认后发）、`delay`（延迟若干分钟自动发，期间可改）、`auto`（拟好就发）；有每小时／每天上限和随机间隔，新绑定的号默认是「确认后发」。
- **过滤和线索**：敏感词（投诉、退款等）转人工；意向词（多少钱、怎么买等）标成线索，单独一页跟进。
- **评论博主**：添加别的博主的主页，平台定时看主页、读新作品（视频画面、音频、热评、笔记正文），让 AI 写一条评论，审核后或自动发出，并回读核对是否真的发出。
  - 视频号这一项由运行在用户自己 Windows 电脑上的「小助手」（`helper/`）配合电脑版微信完成；
  - 抖音、快手、小红书、B站、小黑盒由服务器上的无头浏览器用你自己的账号完成。
  - 遇到平台弹出的人机验证时，平台只把画面交给账号主人在网页里**自己**处理，程序不会自动过验证。
- **总览和作品**：各号评论量、待处理数、作品列表和数据。
- **通知**：可配置企业微信、飞书、钉钉群机器人地址，有需要处理的事项时发通知（地址会做内网探测防护）。
- **记录**：操作和同步日志，方便排查。

## 本地运行

需要：Windows 10/11（小助手和部分加密功能用到 Windows DPAPI；平台本身也能在其他系统上跑大部分功能）、[uv](https://docs.astral.sh/uv/)、Python 3.11 及以上（3.12 起会额外装 PyAV 用于读视频）。抖音等浏览器平台需要本机装有 Chrome 或 Edge。

```powershell
# 1. 安装依赖
uv sync

# 2. 配置 AI（密钥只放环境变量，不写进文件）
#    在 config.toml 的 [ai] 里改 provider / model / base_url；密钥变量名默认是 SPH_AI_API_KEY
$env:SPH_AI_API_KEY = "你的密钥"

# 3. 建第一个管理员
uv run sph-reply adduser admin --admin

# 4. 启动网页平台（默认 http://127.0.0.1:8787，会自动打开浏览器）
uv run sph-reply web
```

也可以直接双击 `启动平台.bat`（等同于 `uv run sph-reply web`）。只想看看界面，可以用演示模式：`uv run sph-reply --demo web`（假数据，不连任何平台）。

### 配置说明（`config.toml`）

- `[ai]`：`provider` 可选 `openai`（任何 OpenAI 兼容接口）、`anthropic`、`none`；`base_url` 填到 `/v1` 为止，留空用官方地址；`api_key_env` 是放密钥的环境变量名。
- `[reply]`、`[limits]`、`[filter]`、`[leads]`、`[blogger]`：回复模式、发送节奏、关键词等初始值，网页「设置」里改过的值优先。
- `[web]`：监听地址和端口，默认只本机访问。
- `[db]`：默认 SQLite（数据在 `data/`）；也支持 MySQL，密码用 Windows DPAPI 加密后放文件，不写进配置。
- `[platforms]`：要开放更多平台时加一节，例如：

  ```toml
  [platforms]
  enabled = ["channels", "douyin", "kuaishou", "xiaohongshu", "bilibili", "heybox"]
  ```

- `[browser]`：浏览器平台用的 Chrome 路径（`chrome_path`，留空自动找 Chrome／Edge）等。

所有运行数据（评论库、登录凭证、密钥文件、素材）都在 `data/`，已被 `.gitignore` 排除，不要提交。

### 跑测试

```powershell
uv run python -X utf8 -m pytest -q          # 平台（不连网、不连真实平台）
cd helper
uv sync
uv run python -X utf8 -m pytest -q          # 小助手
```

## 视频号小助手（`helper/`）

运行在用户自己 Windows 电脑上的小程序，与电脑版微信 4.1.x 搭配，用进程内 mitmproxy（只拦微信内置浏览器进程）把脚本注入视频号页面，按平台派发的任务读博主视频、发评论并回读核对。使用前要用户**自己**安装 mitmproxy 根证书，详见 [`docs/小助手使用说明.md`](docs/小助手使用说明.md) 和 [`helper/README.md`](helper/README.md)。第三方组件授权见 `helper/第三方授权说明.txt`。

## 目录结构

```
sph_reply/            平台源码（FastAPI 后端、引擎、存储、各平台客户端）
  platforms/          视频号以外各平台的读评论、发回复、评论博主客户端
  browser/            无头浏览器池（CDP）
  webui/              网页前端（原生 JS + CSS，无构建步骤）
helper/               视频号小助手（Windows，mitmproxy）
  sph_helper/         小助手源码
  tests/              小助手测试
tests/                平台测试（fixtures/ 是脱敏后的平台响应样本）
design/               界面样式源文件和生成脚本（build_ui.py 生成 webui 的 app.css、index.html）
docs/                 小助手使用说明
config.toml           配置文件（初始值）
启动平台.bat           Windows 一键启动
```

## 免责声明

- 本项目**仅供学习研究**，以及管理**你自己拥有或已获授权**的账号。
- 使用时请遵守各平台的用户协议、社区规范和相关法律法规；自动化操作可能违反部分平台的规则，导致限流、封号等后果，风险由使用者自行承担。
- **不得**用于刷屏、批量引流、营销骚扰、冒充他人、收集他人个人信息或任何违法违规用途。
- 本项目与微信、抖音、快手、小红书、哔哩哔哩、小黑盒等平台没有任何关联，也未获得其认可。
- 作者不对任何人使用或滥用本项目造成的任何直接或间接后果负责。

## 许可证

[MIT](LICENSE)。本仓库只包含源码；依赖（如 PyAV 自带的 FFmpeg、x264）由各自的许可证约束，安装时由 uv 从 PyPI 下载。
