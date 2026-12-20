# soulseek-mcp

[English](README.md) | 中文文档

一个 **AI-First（面向大模型优化）的 Soulseek MCP 服务器**，底层对接开源无头客户端 [`slskd`](https://github.com/slskd/slskd)。

与直接把 `slskd` 数十个原始 OpenAPI 接口搬运给大模型、动辄用上千条零散文件路径撑爆上下文的做法不同，`soulseek-mcp` 围绕真实听歌/淘歌工作流抽象出 10 个精干的高层工具，覆盖**智能聚类挑源、完整曲目单缓存查看、整专或按曲部分下载、浏览同好共享目录、批量歌单预览入队、进度追踪与失败换源重试、本机 `slskd` 按需启停**。

## 为什么做 `soulseek-mcp`？

| 方案 | 特点与局限 |
| :--- | :--- |
| 原始 OpenAPI 透传型 `slskd` MCP | 1:1 暴露零碎底层接口，搜索返回海量未聚类路径撑爆 Token，缺少打分筛选、批量预览与自动换源。 |
| 协议库直连型（`aioslsk`） | 受限于 Soulseek 单点登录（会与桌面端互踢）；关闭 AI 对话时下载队列直接中断；无 Web 控制台。 |
| **`soulseek-mcp`** | 底层用 **`slskd` REST API** 稳健挂机下载 + 自带 Web UI，上层提供 **AI-First 聚类打分与工作流编排**，并支持本机按需自动拉起与优雅关闭。 |

## 核心特性

- **目录聚类 & 无格式偏见的可用性打分**：自动等待 P2P 搜索结果，按 `(Peer, 目录)` 聚合成完整专辑，过滤锁定/0 字节文件并做 Peer 多样性分散；默认不强加格式偏见，优先按**空闲上传槽位、队列长度、上传速度、完整度**综合排序，同时支持随时通过 `format_filter`（`"flac"`、`"lossless"`、`"mp3_320"`、`"mp3"` 等）和 `min_bitrate` 按需筛选。
- **短 ID 候选缓存 & 零请求看全曲目单 & 挑歌部分下载**：搜索时将每个候选目录的完整文件列表缓存在内存中。遇到 32 首或 200 首的大合集，调用 `get_candidate_files(candidate_id)` 即可**零网络请求**直接看全曲目单与 1-based 编号，再用 `download_candidate(candidate_id, indices=[...]/filenames=[...])` 精准挑着下（不传则保持整张专辑下载）。
- **直翻同好共享目录**：调用 `browse_user_directory(username, directory_prefix=...)` 直接浏览指定 Peer 的共享文件夹，支持路径前缀过滤与上限截断，遇到拒载或超时返回清晰提示。
- **批量歌单/专辑匹配（默认先预览再入队）**：一次最多支持 50 条清单，为每首自动匹配 `#1` 主源和来自不同 Peer 的 `#2` 备选源；默认输出匹配预览表（`batch_id`），用户确认后调用 `enqueue_batch` 一键入队（也支持 `auto_enqueue=True` 直接开下）。
- **下载监控与失败自动换源**：按进行中/排队中/已完成/失败汇总队列；取消卡死任务时自动兼容 `slskd 0.26.2` 的两步删除机制，并可自动排除原失败 Peer 重新搜寻新源。
- **灵活的 `slskd` 生命周期**：既可连接 NAS / Docker / 远程服务器上已有的 `slskd`，也可开启 `SLSKD_AUTO_START=true` 实现**本机按需自动拉起**（独立进程脱离聊天会话，关对话也能挂后台下完）与有活跃下载保护的 `stop_service` 优雅停机。
- **开箱即用的交互式初始化向导（`soulseek-mcp-init`）**：一条命令自定义 Soulseek 新账号密码、下载/上传目录、Web 控制台账密，自动生成脱敏 `slskd.yml`、导出私密账密备忘 `.txt` 并输出可直接粘贴的 MCP 配置。
- **全客户端兼容**：标准 `stdio` MCP（基于 `mcp>=2.0.0` `MCPServer`），支持 Antigravity、Claude Desktop、Claude Code、Cursor、Windsurf 等所有 MCP 客户端。

---

## 快速开始

### 1. 前置准备

- **Python 3.11+** 与 [`uv`](https://docs.astral.sh/uv/)
- **`slskd`**（前往 [GitHub Releases](https://github.com/slskd/slskd/releases) 下载对应平台版本，macOS Apple Silicon 选 `osx-arm64`，已基于 **`slskd 0.26.2`** 完整实测）

> **与 SoulseekQt / Nicotine+ 共存提示**：Soulseek 协议规定**同一个账号同一时间只能登录一个客户端**。如果你平时还在用桌面端，请为 `slskd` 单独起一个全新用户名（Soulseek 服务器会在首次登录时自动注册未占用的用户名），并错开监听端口（如 `50300`），两者即可完全和平共处。

### 2. 一键引导配置（推荐）

运行内置的交互式初始化向导 `soulseek-mcp-init`，按提示自定义你的账号密码与目录路径：

```bash
git clone https://github.com/ZYRC-123/soulseek-mcp.git
cd soulseek-mcp
uv sync
uv run soulseek-mcp-init
```

向导会依次引导你完成：
1. **自定义 Soulseek 用户名与密码**（填写全新用户名即可自动注册，留空回车则随机生成）。
2. **自定义下载目录与共享上传目录**（建议共享至少一个音乐目录，防止部分 Peer 拒绝 0 共享用户下载）。
3. **自定义 `slskd` Web 控制台账密**，并自动生成高强度 `X-API-Key`。
4. **指定账密备忘 `.txt` 保存路径**（默认 `chmod 600` 仅本用户可读，也可输入 `skip` 跳过），并给出保存提醒。
5. 在仓库外写入 `slskd.yml`（`chmod 600`），并在终端打印可直接复制粘贴的 `mcpServers` JSON 配置。

> **安全提醒**：请务必妥善保存生成的 Soulseek 账号与 Web 控制台账密，**切勿将 `slskd.yml`、`.env` 或账密 `.txt` 文件提交到 Git 仓库**。

<details>
<summary>备选：手动配置</summary>

1. 将 [docs/slskd.example.yml](docs/slskd.example.yml) 复制到 `~/.local/share/slskd/slskd.yml`（保存在仓库目录外），填入你的账号、目录与 API Key。
2. 本地调试可参考 [.env.example](.env.example) 创建 `.env`。

</details>

### 3. 接入 AI 客户端

#### 本地克隆模式（`uv run`）

将以下配置写入客户端的 MCP 配置文件（如 Antigravity 的 `~/.gemini/config/mcp_config.json`、Claude Desktop 的 `claude_desktop_config.json` 或 Cursor 的 `~/.cursor/mcp.json`）：

```json
{
  "mcpServers": {
    "soulseek": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/soulseek-mcp", "soulseek-mcp"],
      "env": {
        "SLSKD_URL": "http://127.0.0.1:5030",
        "SLSKD_API_KEY": "你的-slskd-api-key",
        "SLSKD_AUTO_START": "true",
        "SLSKD_BIN": "/Users/you/.local/bin/slskd",
        "SLSKD_APP_DIR": "/Users/you/.local/share/slskd"
      }
    }
  }
}
```

#### 免克隆直接运行（`uvx`）

```json
{
  "mcpServers": {
    "soulseek": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ZYRC-123/soulseek-mcp.git", "soulseek-mcp"],
      "env": {
        "SLSKD_URL": "http://127.0.0.1:5030",
        "SLSKD_API_KEY": "你的-slskd-api-key"
      }
    }
  }
}
```

---

## 环境变量说明

| 变量名 | 必填 | 默认值 | 说明 |
| :--- | :--- | :--- | :--- |
| `SLSKD_URL` | 否 | `http://127.0.0.1:5030` | 本地或远程/Docker/NAS `slskd` 地址 |
| `SLSKD_API_KEY` | 是* | `""` | `slskd.yml` 中配置的 `X-API-Key`（*开启认证时必填） |
| `SLSKD_AUTO_START` | 否 | `false` | 设为 `true` 时支持本机按需自动拉起 `slskd` |
| `SLSKD_BIN` | 开启自动拉起时 | `None` | 本机 `slskd` 可执行文件路径 |
| `SLSKD_APP_DIR` | 否 | `None` | `slskd` 配置与数据目录（`--app-dir`） |
| `SLSKD_START_TIMEOUT` | 否 | `25` | 等待自动拉起并完成 Soulseek 登录的超时秒数 |
| `SLSKD_SEARCH_TIMEOUT` | 否 | `12` | 默认 P2P 搜索结果收集秒数 |
| `SLSKD_HTTP_TIMEOUT` | 否 | `15` | 调用 `slskd` REST API 的单次 HTTP 超时秒数 |

### `slskd 0.26.2` 兼容性说明

- **优雅关闭（`stop_service`）**：`slskd 0.26.2` 在默认 API Key 认证下会拒绝 `DELETE /api/v0/application`（返回 `401`）。对于本机由 `soulseek-mcp` 自动拉起的 `slskd`，服务会在 `<SLSKD_APP_DIR>/slskd-mcp.pid` 记录 PID 并自动回退至 `SIGTERM` 优雅停机；远程/Docker 部署的 `slskd` 请在宿主机管理停启。
- **取消并移除（`manage_download`）**：`slskd 0.26.2` 取消活跃/请求中任务时首次 `DELETE ?remove=true` 仅将其置为 `Completed, Cancelled`，`manage_download` 会自动补发第二次删除确保队列干净。

---

## 工具清单

| 工具名 | 作用 |
| :--- | :--- |
| `service_status` | 查看 `slskd` 连通性、Soulseek 登录状态、Web UI 地址与下载统计 |
| `stop_service` | 优雅关闭本机 `slskd`（仍有活跃/排队下载时默认拦截并提示，除非 `force=True`） |
| `search_music` | 搜索 Soulseek、聚合专辑目录并按可用性与完整度排序，返回 Top-N 短 ID（支持 `format_filter`、`min_bitrate`、`exclude_users`） |
| `get_candidate_files` | 零网络请求返回指定 `candidate_id` 缓存的完整文件清单与 1-based 编号（适合大专辑/合集挑歌） |
| `download_candidate` | 按 `candidate_id` 一键入队整张专辑，或传入 `indices` / `filenames` 仅下载选定曲目（也支持 `username` + `files`） |
| `browse_user_directory` | 调用 `slskd` 浏览指定 Peer 的共享目录，支持 `directory_prefix` 路径过滤与 `limit` 条数上限 |
| `batch_search_playlist` | 批量搜索最多 50 首单曲或专辑，生成含 `#1` 主源与不同 Peer `#2` 备选源的预览表（默认 `auto_enqueue=False`） |
| `enqueue_batch` | 确认入队批量预览中的全部或指定序号（支持指定条目改用 `#2` 备选源） |
| `get_downloads` | 按进行中/排队中/已完成/失败汇总当前下载队列 |
| `manage_download` | 取消并移除卡死/失败任务，可选 `find_alternative=True` 自动排除失败 Peer 换源重试 |

### 对话示例

- 「帮我在 Soulseek 找坂本龙一《Merry Christmas Mr. Lawrence》的 FLAC 完整专辑，选免排队速度快的」
- 「先展开看一下 `s1-c1` 的完整曲目单，然后只下载第 1、4、7 首」
- 「翻一下用户 `audiophile` 在 `Music/Ambient` 下的共享目录，看看还有哪些好专辑」
- 「下载候选 `s1-c1`，连封面一起下」
- 「按这个 10 首歌单搜一下 320kbps MP3，先出匹配预览表给我确认再下」
- 「查一下下载队列，如果有超时的帮我取消并换个源重试」
- 「全部下完了，帮我关掉后台 `slskd`」

---

## 本地开发与测试

```bash
uv sync --all-groups
uv run ruff check src tests
uv run pytest -v
```

## 开源协议

[MIT](LICENSE)
