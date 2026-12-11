"""Lifecycle management for optional on-demand local slskd startup & shutdown."""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import subprocess
import time
from pathlib import Path
from typing import Any

from soulseek_mcp.client import (
    SlskdApiError,
    SlskdAuthError,
    SlskdClient,
    SlskdConnectionError,
    SlskdError,
    flatten_downloads,
)
from soulseek_mcp.config import Settings


def _is_logged_in(server_state: dict[str, Any]) -> tuple[bool, bool, str]:
    """Extract (connected, logged_in, state_text) defensively across slskd versions."""
    state_text = str(server_state.get("state") or "")
    lower = state_text.lower()

    connected = bool(server_state.get("isConnected")) or (
        "connected" in lower and "disconnected" not in lower
    )
    logged_in = bool(server_state.get("isLoggedIn")) or ("loggedin" in lower)
    return connected, logged_in, state_text or "Unknown"


class SlskdLifecycleManager:
    """Manages reachability, optional detached auto-start, and safe shutdown of slskd."""

    def __init__(self, settings: Settings, client: SlskdClient) -> None:
        self._settings = settings
        self._client = client

    def _pid_file(self) -> Path:
        base_dir = (
            Path(self._settings.slskd_app_dir)
            if self._settings.slskd_app_dir
            else Path.home() / ".local" / "share" / "slskd"
        )
        return base_dir / "slskd-mcp.pid"

    def _spawn_local_slskd(self) -> int:
        """Spawn a detached local slskd process that outlives the MCP stdio session."""
        if not self._settings.slskd_bin:
            raise SlskdError(
                "SLSKD_AUTO_START is enabled, but SLSKD_BIN is not configured. "
                "Set SLSKD_BIN to your local slskd binary path."
            )

        binary = Path(self._settings.slskd_bin)
        if not binary.is_file():
            raise SlskdError(f"slskd binary not found at: {binary}")
        if not os.access(binary, os.X_OK):
            raise SlskdError(f"slskd binary is not executable: {binary}")

        cmd = [str(binary)]
        log_dir = (
            Path(self._settings.slskd_app_dir)
            if self._settings.slskd_app_dir
            else Path.home() / ".local" / "share" / "slskd"
        )
        log_dir.mkdir(parents=True, exist_ok=True)
        if self._settings.slskd_app_dir:
            cmd.extend(["--app-dir", str(log_dir)])

        log_path = log_dir / "slskd-mcp-spawn.log"
        with log_path.open("ab") as log_file:
            proc = subprocess.Popen(
                cmd,
                cwd=str(binary.resolve().parent),
                stdin=subprocess.DEVNULL,
                stdout=log_file,
                stderr=subprocess.STDOUT,
                start_new_session=True,
                close_fds=True,
            )
        with contextlib.suppress(OSError):
            self._pid_file().write_text(str(proc.pid), encoding="utf-8")
        return proc.pid

    def _terminate_local_pid(self) -> bool:
        """Send SIGTERM to a locally spawned slskd PID for graceful .NET shutdown."""
        pid_path = self._pid_file()
        if not pid_path.is_file():
            return False
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return False

        try:
            os.kill(pid, signal.SIGTERM)
        except ProcessLookupError:
            with contextlib.suppress(OSError):
                pid_path.unlink()
            return False
        except PermissionError:
            return False

        with contextlib.suppress(OSError):
            pid_path.unlink()
        return True

    async def ensure_ready(self) -> dict[str, Any]:
        """Ensure slskd is reachable and logged into the Soulseek network."""
        spawned_pid: int | None = None

        try:
            state = await self._client.get_server_state()
            connected, logged_in, state_text = _is_logged_in(state)
            if connected and logged_in:
                return {
                    "auto_started": False,
                    "server_state": state_text,
                    "address": state.get("address"),
                }
        except SlskdConnectionError:
            if not self._settings.slskd_auto_start:
                raise SlskdConnectionError(
                    f"slskd is not reachable at {self._settings.slskd_url}. "
                    "Start slskd manually, or enable SLSKD_AUTO_START=true with SLSKD_BIN."
                ) from None
            spawned_pid = self._spawn_local_slskd()

        deadline = time.monotonic() + self._settings.slskd_start_timeout
        connect_triggered = False
        last_error: str = "timed out waiting for slskd"

        while time.monotonic() < deadline:
            try:
                state = await self._client.get_server_state()
                connected, logged_in, state_text = _is_logged_in(state)
                if connected and logged_in:
                    return {
                        "auto_started": spawned_pid is not None,
                        "spawned_pid": spawned_pid,
                        "server_state": state_text,
                        "address": state.get("address"),
                    }
                lower = state_text.lower()
                if (
                    not connect_triggered
                    and "disconnected" in lower
                    and "connecting" not in lower
                ):
                    await self._client.connect_server()
                    connect_triggered = True
                last_error = f"slskd reachable, waiting for Soulseek login (state={state_text})"
            except SlskdConnectionError as exc:
                last_error = str(exc)

            await asyncio.sleep(0.5)

        raise SlskdError(
            f"slskd did not become ready within {self._settings.slskd_start_timeout}s: {last_error}"
        )

    async def get_status(self, *, auto_start: bool = False) -> dict[str, Any]:
        """Return a structured snapshot of slskd and Soulseek connection health."""
        auto_started = False
        if auto_start:
            ready = await self.ensure_ready()
            auto_started = bool(ready.get("auto_started"))

        try:
            app_info = await self._client.get_application()
            server_state = await self._client.get_server_state()
            raw_downloads = await self._client.get_downloads()
        except SlskdConnectionError:
            return {
                "reachable": False,
                "soulseek_connected": False,
                "soulseek_logged_in": False,
                "server_state": "Stopped / Unreachable",
                "web_ui_url": self._settings.slskd_url,
                "auto_start_enabled": self._settings.slskd_auto_start,
                "auto_started": False,
                "downloads_summary": {
                    "active": 0,
                    "queued": 0,
                    "completed": 0,
                    "failed": 0,
                },
            }

        connected, logged_in, state_text = _is_logged_in(server_state)
        transfers = flatten_downloads(raw_downloads)
        counts = {"active": 0, "queued": 0, "completed": 0, "failed": 0}
        for item in transfers:
            counts[item.status_bucket] = counts.get(item.status_bucket, 0) + 1

        return {
            "reachable": True,
            "soulseek_connected": connected,
            "soulseek_logged_in": logged_in,
            "server_state": state_text,
            "slskd_version": (app_info.get("version") or {}).get("current")
            if isinstance(app_info.get("version"), dict)
            else app_info.get("version"),
            "web_ui_url": self._settings.slskd_url,
            "auto_start_enabled": self._settings.slskd_auto_start,
            "auto_started": auto_started,
            "downloads_summary": counts,
        }

    async def stop_service(self, *, force: bool = False) -> dict[str, Any]:
        """Gracefully stop slskd unless active/queued downloads exist and force=False."""
        try:
            raw_downloads = await self._client.get_downloads()
        except SlskdConnectionError:
            return {
                "stopped": False,
                "already_stopped": True,
                "message": "slskd is already stopped or unreachable.",
            }

        transfers = flatten_downloads(raw_downloads)
        in_flight = [t for t in transfers if t.status_bucket in ("active", "queued")]
        if in_flight and not force:
            return {
                "stopped": False,
                "blocked_by_active_downloads": True,
                "in_flight_count": len(in_flight),
                "in_flight_sample": [t.to_dict() for t in in_flight[:5]],
                "message": (
                    f"Refused to stop slskd because {len(in_flight)} download(s) are still "
                    "active or queued. Re-run with force=True to stop anyway."
                ),
            }

        try:
            await self._client.stop_application()
            with contextlib.suppress(OSError):
                self._pid_file().unlink(missing_ok=True)
            return {
                "stopped": True,
                "method": "api",
                "in_flight_interrupted": len(in_flight),
                "message": "Sent graceful shutdown signal to slskd via API.",
            }
        except (SlskdAuthError, SlskdApiError) as exc:
            if self._terminate_local_pid():
                return {
                    "stopped": True,
                    "method": "local_sigterm",
                    "in_flight_interrupted": len(in_flight),
                    "message": (
                        "slskd API rejected remote shutdown; sent graceful SIGTERM to the "
                        "locally managed slskd process."
                    ),
                }
            return {
                "stopped": False,
                "message": (
                    f"slskd API rejected shutdown ({exc}) and no local managed PID file was "
                    "found. Stop slskd manually if it was started outside soulseek-mcp."
                ),
            }
