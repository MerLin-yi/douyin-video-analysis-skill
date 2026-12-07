# douyin-video-analysis

面向支持 Skills 与 MCP 的 AI Agent（如 Antigravity、Codex、Claude Code 等）的公开抖音链接分析方案，包含 **`douyin-video-analysis` Skill** 与本地零 Cookie MCP 服务（`douyin-video-service`）。

## 核心能力

- **零登录、无 Cookie**：每次请求启动全新、无持久化数据的 Chromium 会话，不读取浏览器用户资料，不保存或请求任何 Cookie / Token。
- **视频与图文全支持**：自动识别公开短视频（`/video/`）与图文作品（`/note/`），包括纯静态长图（`static_image`）与实况图文（`live_photo`）及原声音轨。
- **本地音视频解析**：基于 `PyAV` 解码音轨（无需额外安装系统 `ffmpeg`）、本地 `faster-whisper` 生成带时间戳转录、`OpenCV` 抽取关键帧，并将视频关键帧或图文原图作为原生 MCP Image 返回给视觉模型。
- **长视频分段与缓存复用**：长视频（默认超过 600s）自动启用 5 窗分段采样转写（`sampled_windows`）；支持本地缓存复用（`cache_hit`），并在请求更高 `detail` 等级时自动升档穿透刷新。
- **关键时刻补帧**：支持通过 `inspect_moment` 对已分析视频或实况图文虚拟时间轴上的指定时间点补取高分辨率画面。

## 仓库结构

```text
.
├── douyin-video-analysis/
│   └── SKILL.md                  # Agent Skill 规范与证据分级工作流
├── scripts/
│   └── check_mcp.py              # 本地 MCP 服务端握手与工具列表校验脚本
├── server.py                     # douyin-video-service MCP 服务主程序
├── test_long_video_and_cache.py  # 核心逻辑单元测试
├── start_server.cmd              # Windows 通用启动脚本（支持 PYTHON_EXE / .venv / python）
├── start.vbs                     # Windows 后台静默启动入口
├── requirements.txt              # Python 第三方依赖
├── LICENSE                       # MIT License
└── README.md
```

## MCP 工具一览

服务默认监听 `http://127.0.0.1:8002/mcp`（Streamable HTTP 传输）：

| 工具 | 作用 |
|---|---|
| `analyze_douyin(share_text, detail="standard")` | 分析公开抖音视频或图文分享链接，返回转录、关键帧或图文原图（`detail` 支持 `brief` / `standard` / `detailed`） |
| `get_video_info(url)` | 获取标题、媒体类型等公开页面元信息，不下载媒体 |
| `analyze_video(url)` | `analyze_douyin(url, "standard")` 的兼容入口 |
| `inspect_moment(analysis_id, timestamp_seconds, frame_count)` | 对已分析视频或实况图文时间点附近补取高分辨率画面 |

## 快速开始

### 1. 环境要求

- Python 3.12+
- 本机已安装 Google Chrome 或 Microsoft Edge（Windows 会自动探测默认安装路径；macOS / Linux 或自定义浏览器路径可通过环境变量 `DOUYIN_CHROME_PATH` 指定）

### 2. 安装依赖

```bash
python -m venv .venv
# Windows PowerShell:
.venv\Scripts\Activate.ps1
# macOS / Linux:
# source .venv/bin/activate

pip install -r requirements.txt
```

### 3. 启动本地服务

直接前台运行：

```bash
python server.py
```

或在 Windows 下双击 `start.vbs` 后台启动（日志输出至 `server.log`）。服务启动后，可运行以下命令验证 MCP 握手与工具列表：

```bash
python scripts/check_mcp.py
```

### 4. 安装 Skill

将仓库中的 `douyin-video-analysis/` 文件夹复制到所用客户端的 Skills 目录：

- 通用 / Antigravity：`~/.agents/skills/douyin-video-analysis/`
- Codex：`~/.codex/skills/douyin-video-analysis/`
- Claude Code：`~/.claude/skills/douyin-video-analysis/`

### 5. 配置 MCP Server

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

## 环境变量

| 变量名 | 默认值 | 说明 |
|---|---|---|
| `DOUYIN_CHROME_PATH` | 自动探测 | 指定 Chrome / Edge / Chromium 可执行文件路径 |
| `DOUYIN_WHISPER_MODEL` | `base` | `faster-whisper` 模型名称 |
| `DOUYIN_FULL_TRANSCRIBE_MAX_SECONDS` | `600` | 视频全量转写时长上限（秒），超出后自动降级为 5 窗采样 |
| `DOUYIN_NOTE_AUDIO_FULL_TRANSCRIBE_MAX_SECONDS` | `90` | 图文原声音轨全量转写时长上限（秒） |

## 测试命令

```bash
python -m py_compile server.py scripts/check_mcp.py
python -m unittest discover -s . -p "test_*.py" -v
```

## 边界与声明

- 本项目仅用于公开抖音链接的内容理解与证据化分析，不提供下载器、批量采集、账号管理或内容发布功能。
- 严禁请求、读取、存储或导出任何浏览器 Cookie、登录令牌或 API 密钥。
