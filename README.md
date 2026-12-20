# soulseek-mcp

English | [中文文档](README_CN.md)

An **AI-first Model Context Protocol (MCP) server** for Soulseek, powered by [`slskd`](https://github.com/slskd/slskd).

Instead of dumping raw OpenAPI endpoints and thousands of ungrouped P2P file paths into your LLM context window, `soulseek-mcp` provides 10 cohesive, task-oriented tools designed specifically for conversational music discovery, smart source selection, partial album downloads, peer browsing, and reliable background downloading.

## Why `soulseek-mcp`?

| Approach | Trade-offs |
| :--- | :--- |
| Raw OpenAPI `slskd` wrappers | Expose dozens of low-level endpoints; raw P2P searches flood LLM context with thousands of ungrouped paths and require manual polling. |
| Direct embedded P2P (`aioslsk`) | Single-login conflicts with desktop clients; closing your AI chat kills queued downloads; no persistent Web UI or resilient daemon. |
| **`soulseek-mcp`** | Built on **`slskd` REST API** for rock-solid background queues + Web UI, with an **AI-first ranking/clustering layer** and optional on-demand local `slskd` lifecycle management. |

## Features

- **Smart Clustering & Availability-First Ranking**: Automatically waits for P2P responses, clusters album folders per peer, filters locked/0-byte files, diversifies peers, and ranks by **free upload slot, queue length, upload speed, and completeness** — with no fixed audio format bias unless you ask for one (`format_filter="flac"`, `"lossless"`, `"mp3_320"`, `"mp3"`, etc.).
- **Short Candidate IDs & Instant Full Tracklists**: Returns compact Top-N summaries (`s1-c1`, `s1-c2`, ...) while caching every file in memory. Call `get_candidate_files(candidate_id)` to inspect all tracks of a 32-track or 200-track box set with **zero extra network calls**, then use `download_candidate(candidate_id, indices=[...]/filenames=[...])` to download only the tracks you want (or omit both to download the whole album).
- **Direct Peer Directory Browsing**: Call `browse_user_directory(username, directory_prefix=...)` to explore a favorite peer's shared folders directly with prefix filtering, capped output, and clear timeout/rejection diagnostics.
- **Batch Playlist & Album Hunting**: Feed up to 50 tracks or albums to generate a **preview match table** with `#1` primary and `#2` distinct-peer backup sources (`auto_enqueue=False` by default), then confirm with `enqueue_batch` (or set `auto_enqueue=True` to start immediately).
- **Download Monitoring & Auto Re-Source Retry**: Summarize active, queued, completed, and failed transfers; cancel/remove stuck items cleanly (handling `slskd 0.26.2`'s two-step cancel-then-remove behavior) and automatically re-search while excluding the failed peer.
- **Flexible `slskd` Lifecycle**: Connect to an existing remote/Docker/NAS `slskd` instance, **or** enable `SLSKD_AUTO_START=true` to spawn a detached local `slskd` on demand (survives chat restarts so queued downloads finish) and stop it safely when idle.
- **Interactive Setup Wizard (`soulseek-mcp-init`)**: One command to set your Soulseek username/password, download & share directories, Web UI credentials, and export a private credentials backup `.txt` file.
- **Universal MCP Compatibility**: Standard `stdio` server (built on `mcp>=2.0.0` `MCPServer`) compatible with Antigravity, Claude Desktop, Claude Code, Cursor, Windsurf, and any MCP host.

---

## Quick Start

### 1. Install Prerequisites

- **Python 3.11+** and [`uv`](https://docs.astral.sh/uv/)
- **`slskd`** ([official releases](https://github.com/slskd/slskd/releases) for macOS Apple Silicon `osx-arm64`, Intel `osx-x64`, Linux, Windows, or Docker) — verified with **`slskd 0.26.2`**.

> **Coexisting with SoulseekQt / Nicotine+**: Soulseek only allows **one active login per username**. Create a dedicated username for `slskd` (the Soulseek server registers unused usernames automatically on first login) and use a separate `listen_port` (e.g. `50300`) so both clients run side-by-side without kicking each other offline.

### 2. Configure `slskd` (Interactive Wizard — Recommended)

Run the built-in setup wizard to choose your own Soulseek username & password, download/upload directories, Web UI login, and credentials backup file path:

```bash
git clone https://github.com/ZYRC-123/soulseek-mcp.git
cd soulseek-mcp
uv sync
uv run soulseek-mcp-init
```

The wizard will:
1. Ask for your **Soulseek username & password** (enter a brand-new username or press Enter to auto-generate one).
2. Ask for your **Downloads** and **Shared/Uploads** directory paths (sharing at least one music folder prevents peers from rejecting 0-share accounts).
3. Ask for your **`slskd` Web UI username & password** and generate a strong `X-API-Key`.
4. Ask where to save a human-readable **credentials backup `.txt`** (with `chmod 600` permissions) and remind you to keep it safe.
5. Write `slskd.yml` (`chmod 600`) outside the Git repository and print a ready-to-paste `mcpServers` JSON snippet.

> **Important Security Reminder**: Always save/back up your generated Soulseek & Web UI credentials in a private location, and **never commit `slskd.yml`, `.env`, or your credentials `.txt` file to Git**.

<details>
<summary>Alternative: Manual Configuration</summary>

1. Copy [docs/slskd.example.yml](docs/slskd.example.yml) to `~/.local/share/slskd/slskd.yml` (keep it outside this repository) and fill in your credentials, paths, and API key.
2. Optionally copy [.env.example](.env.example) to `.env` for local CLI testing.

</details>

### 3. Register in Your MCP Client

#### Local Clone (`uv run`)

Add this to your MCP client configuration (e.g., Antigravity `~/.gemini/config/mcp_config.json`, Claude Desktop `claude_desktop_config.json`, or Cursor `~/.cursor/mcp.json`):

```json
{
  "mcpServers": {
    "soulseek": {
      "command": "uv",
      "args": ["run", "--directory", "/path/to/soulseek-mcp", "soulseek-mcp"],
      "env": {
        "SLSKD_URL": "http://127.0.0.1:5030",
        "SLSKD_API_KEY": "your-slskd-api-key",
        "SLSKD_AUTO_START": "true",
        "SLSKD_BIN": "/Users/you/.local/bin/slskd",
        "SLSKD_APP_DIR": "/Users/you/.local/share/slskd"
      }
    }
  }
}
```

#### Direct from GitHub (`uvx`, no local clone required)

```json
{
  "mcpServers": {
    "soulseek": {
      "command": "uvx",
      "args": ["--from", "git+https://github.com/ZYRC-123/soulseek-mcp.git", "soulseek-mcp"],
      "env": {
        "SLSKD_URL": "http://127.0.0.1:5030",
        "SLSKD_API_KEY": "your-slskd-api-key"
      }
    }
  }
}
```

---

## Configuration Reference

| Variable | Required | Default | Description |
| :--- | :--- | :--- | :--- |
| `SLSKD_URL` | No | `http://127.0.0.1:5030` | Base URL of your local or remote/Docker/NAS `slskd` instance |
| `SLSKD_API_KEY` | Yes* | `""` | `X-API-Key` from `slskd.yml` (*required when `web.authentication` is enabled) |
| `SLSKD_AUTO_START` | No | `false` | Set `true` to auto-launch local detached `slskd` on demand |
| `SLSKD_BIN` | If auto-start | `None` | Path to local `slskd` executable |
| `SLSKD_APP_DIR` | No | `None` | Path to `slskd` data/config directory (`--app-dir`) |
| `SLSKD_START_TIMEOUT` | No | `25` | Seconds to wait for auto-started `slskd` to log into Soulseek |
| `SLSKD_SEARCH_TIMEOUT` | No | `12` | Default P2P search collection timeout (seconds) |
| `SLSKD_HTTP_TIMEOUT` | No | `15` | HTTP request timeout when talking to `slskd` REST API (seconds) |

### `slskd 0.26.2` Compatibility Notes

- **Graceful Shutdown (`stop_service`)**: `slskd 0.26.2` rejects `DELETE /api/v0/application` with `401 Unauthorized` under default API-key authentication. For locally auto-started `slskd` daemons, `soulseek-mcp` automatically records the managed PID in `<SLSKD_APP_DIR>/slskd-mcp.pid` and falls back to sending a graceful `SIGTERM` (clean .NET shutdown). External/Docker `slskd` instances should be stopped via their host/container manager.
- **Cancel + Remove (`manage_download`)**: On `slskd 0.26.2`, deleting an active/requested transfer with `remove=true` transitions it to `Completed, Cancelled` first; `manage_download` automatically follows up with a second `DELETE ?remove=true` so the queue stays clean.

---

## Available Tools

| Tool | Purpose |
| :--- | :--- |
| `service_status` | Check `slskd` reachability, Soulseek login state, Web UI URL, and download counts |
| `stop_service` | Gracefully stop local `slskd` (blocks if active/queued downloads exist unless `force=True`) |
| `search_music` | Search Soulseek, cluster album folders, score by availability & completeness, return Top-N short IDs (`format_filter`, `min_bitrate`, `exclude_users`) |
| `get_candidate_files` | Return the full cached 1-based indexed file list for a `candidate_id` with zero network calls (ideal for large albums/box sets) |
| `download_candidate` | Enqueue an entire candidate album or a partial subset via `indices` / `filenames` (or raw `username` + `files`) |
| `browse_user_directory` | Browse a specific peer's shared directories via `slskd` with optional `directory_prefix` filtering and file `limit` |
| `batch_search_playlist` | Batch-search up to 50 tracks/albums with a preview match table (`#1` primary + `#2` distinct-peer backup; `auto_enqueue=False` default) |
| `enqueue_batch` | Confirm and enqueue selected indices (or `#2` backups) from a batch preview |
| `get_downloads` | Summarize active, queued, completed, and failed transfers with peer & transfer IDs |
| `manage_download` | Cancel/remove a stuck or failed transfer and optionally re-search excluding the failed peer |

### Example Prompts

- *"Search Soulseek for Ryuichi Sakamoto's Merry Christmas Mr. Lawrence in FLAC and show me the fastest free-slot albums."*
- *"Show me the full tracklist of candidate `s1-c1`, then download only tracks 1, 4, and 7."*
- *"Browse peer `audiophile`'s shared folders under `Music/Ambient` and show me what albums they have."*
- *"Download candidate `s1-c1` with cover art included."*
- *"Here's a 10-track playlist — find high-quality MP3 320kbps sources and show me a preview table before downloading."*
- *"Check my download queue. If anything timed out or errored, cancel it and find a different peer."*
- *"All downloads are done, stop `slskd`."*

---

## Development

```bash
uv sync --all-groups
uv run ruff check src tests
uv run pytest -v
```

## License

[MIT](LICENSE)
