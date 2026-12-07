# douyin-video-analysis-skill

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](LICENSE)
[![Python 3.12+](https://img.shields.io/badge/Python-3.12+-3776AB.svg)](https://www.python.org/)
[![MCP](https://img.shields.io/badge/MCP-Streamable%20HTTP-00A67E.svg)](https://modelcontextprotocol.io/)
[![Release](https://img.shields.io/github/v/release/MerLin-yi/douyin-video-analysis-skill)](https://github.com/MerLin-yi/douyin-video-analysis-skill/releases)

面向支持 Skills 与 MCP 的 AI 助手（如 **Antigravity**、**Codex**、**Claude Code** 等）的公开抖音链接分析方案。在对话中直接粘贴公开抖音分享链接，AI 即可结合语音转录与关键画面/原图完成证据化内容梳理。

> **重要说明**：本方案由两部分组成——**① Skill 规范（`skills/douyin-video-analysis/SKILL.md`）** + **② 本地零 Cookie MCP 服务（`server.py`）**。两者配合才能在对话中自动解析视频与图文。

---

## 核心能力

- **零登录、无 Cookie**：每次请求启动全新、无持久化数据的 Chromium 会话，不读取浏览器用户资料，不保存或请求任何 Cookie / Token。
- **视频与图文全支持**：自动识别公开短视频（`/video/`）与图文作品（`/note/`），支持纯静态长图（`static_image`）及实况图文（`live_photo`）与原声音轨。
- **本地音视频解析**：基于 `PyAV` 解码音轨（无需额外安装系统 `ffmpeg`）、本地 `faster-whisper` 生成带时间戳转录、`OpenCV` 抽取关键帧，并将视频关键帧或图文原图作为原生 MCP Image 返回给视觉模型。
- **长视频分段与缓存复用**：长视频（默认超过 600s）自动启用 5 窗分段采样转写（`sampled_windows`）；支持本地缓存复用（`cache_hit`），并在请求更高 `detail` 等级时自动升档穿透刷新。
- **关键时刻补帧**：支持通过 `inspect_moment` 对已分析视频或实况图文虚拟时间轴上的指定时间点补取高分辨率画面。

---

## 下载与安装（3 种方式）

### 方式 A：直接下载压缩包（不会用 Git 也能用）

1. 点击本页右上角绿色 **`Code`** 按钮 → 选择 **`Download ZIP`**（或前往 **[Releases 页面](https://github.com/MerLin-yi/douyin-video-analysis-skill/releases)** 下载最新版源码包）并解压。
2. 在解压后的文件夹中运行一键安装脚本（会自动创建 `.venv`、安装依赖，并把 Skill 复制到你的 AI 客户端目录）：

**Windows（PowerShell）：**

```powershell
powershell -ExecutionPolicy Bypass -File .\setup.ps1
```

**macOS / Linux：**

```bash
bash ./setup.sh
```

> 运行脚本前请确保本机已安装 **Python 3.12+** 与 **Google Chrome 或 Microsoft Edge**。

### 方式 B：`git clone` + 一键脚本（推荐开发者）

```bash
git clone https://github.com/MerLin-yi/douyin-video-analysis-skill.git
cd douyin-video-analysis-skill
```

然后按所在系统运行：
- Windows：`powershell -ExecutionPolicy Bypass -File .\setup.ps1`
- macOS / Linux：`bash ./setup.sh`

### 方式 C：使用 `npx skills` 单独安装 Skill

```bash
npx skills add MerLin-yi/douyin-video-analysis-skill
```

> **注意**：`npx skills add` 仅会安装 `SKILL.md` 提示词规范，**不会启动本地分析服务**。仍需按方式 A 或 B 下载本项目并运行 `server.py`，再在客户端中配置好 `douyin-video-service` MCP 地址。

---

## 启动服务与配置客户端

### 1. 启动本地 MCP 服务

完成一键安装后：

- **Windows 前台启动**：
  ```powershell
  .\.venv\Scripts\python.exe server.py
  ```
- **Windows 后台静默启动**：直接双击根目录的 `start.vbs`（日志输出到 `server.log`）。
- **macOS / Linux 启动**（需先指定本机 Chrome/Chromium 路径）：
  ```bash
  export DOUYIN_CHROME_PATH="/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"
  .venv/bin/python server.py
  ```

服务默认监听 `http://127.0.0.1:8002/mcp`。可通过以下命令校验握手是否成功：

```bash
# Windows
.\.venv\Scripts\python.exe scripts\check_mcp.py
# macOS / Linux
.venv/bin/python scripts/check_mcp.py
```

### 2. 配置客户端 MCP Server

**Codex (`config.toml`)：**

```toml
[mcp_servers.douyin-video-service]
url = "http://127.0.0.1:8002/mcp"
```

**通用 JSON (`mcp_config.json`)：**

```json
{
  "mcpServers": {
    "douyin-video-service": {
      "url": "http://127.0.0.1:8002/mcp"
    }
  }
}
```

配置完成后重启客户端，即可在对话中直接粘贴公开抖音分享链接进行分析。

> **懒人技巧**：也可以直接把本仓库地址发给你的 AI 助手，并告诉它：
> `请帮我下载并安装 https://github.com/MerLin-yi/douyin-video-analysis-skill ，按 README 完成本地环境、Skill 和 MCP 配置。`

---

## 仓库结构

```text
.
├── skills/
│   └── douyin-video-analysis/
│       └── SKILL.md              # Agent Skill 规范与证据分级工作流
├── scripts/
│   └── check_mcp.py              # 本地 MCP 服务端握手与工具列表校验脚本
├── server.py                     # douyin-video-service MCP 服务主程序
├── test_long_video_and_cache.py  # 核心逻辑单元测试
├── setup.ps1                     # Windows 一键安装脚本
├── setup.sh                      # macOS / Linux 一键安装脚本
├── start_server.cmd              # Windows 通用启动脚本（支持 PYTHON_EXE / .venv / python）
├── start.vbs                     # Windows 后台静默启动入口
├── requirements.txt              # Python 第三方依赖
├── LICENSE                       # MIT License
└── README.md
```

---

## MCP 工具一览

| 工具 | 作用 |
|---|---|
| `analyze_douyin(share_text, detail="standard")` | 分析公开抖音视频或图文分享链接，返回转录、关键帧或图文原图（`detail` 支持 `brief` / `standard` / `detailed`） |
| `get_video_info(url)` | 获取标题、媒体类型等公开页面元信息，不下载媒体 |
| `analyze_video(url)` | `analyze_douyin(url, "standard")` 的兼容入口 |
| `inspect_moment(analysis_id, timestamp_seconds, frame_count)` | 对已分析视频或实况图文时间点附近补取高分辨率画面 |

---

## 环境变量

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `DOUYIN_CHROME_PATH` | 自动探测 | 指定 Chrome / Edge / Chromium 可执行文件路径 |
| `DOUYIN_WHISPER_MODEL` | `base` | `faster-whisper` 模型名称 |
| `DOUYIN_FULL_TRANSCRIBE_MAX_SECONDS` | `600` | 视频全量转写时长上限（秒），超出后自动降级为 5 窗采样 |
| `DOUYIN_NOTE_AUDIO_FULL_TRANSCRIBE_MAX_SECONDS` | `90` | 图文原声音轨全量转写时长上限（秒） |

---

## 常见问题（FAQ）

1. **首次分析视频为什么比较慢？**
   第一次运行 `faster-whisper` 时会自动下载语音识别模型权重；后续分析同量级视频会明显更快，再次分析已缓存链接可秒级返回。
2. **macOS / Linux 提示找不到 Chrome 怎么办？**
   `server.py` 默认自动探测 Windows 下的 Chrome/Edge 安装路径；在 macOS 或 Linux 上请设置环境变量 `DOUYIN_CHROME_PATH` 指向本机 Chrome / Chromium 可执行文件。
3. **需要登录抖音账号或导入 Cookie 吗？**
   不需要。本项目严格采用无持久化上下文解析公开分享链接，不支持也不需要任何 Cookie 或登录态。

---

## 测试命令

```bash
python -m py_compile server.py scripts/check_mcp.py
python -m unittest discover -s . -p "test_*.py" -v
```

---

## 边界与声明

- 本项目仅用于公开抖音链接的内容理解与证据化分析，不提供下载器、批量采集、账号管理或内容发布功能。
- 严禁请求、读取、存储或导出任何浏览器 Cookie、登录令牌或 API 密钥。
