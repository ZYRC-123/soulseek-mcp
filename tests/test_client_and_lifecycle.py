"""Unit tests for SlskdClient and SlskdLifecycleManager with respx HTTP mocking."""

from __future__ import annotations

import httpx
import pytest
import respx

from soulseek_mcp.client import SlskdAuthError, SlskdClient, SlskdConnectionError, flatten_downloads
from soulseek_mcp.config import Settings
from soulseek_mcp.lifecycle import SlskdLifecycleManager


@pytest.fixture
def settings() -> Settings:
    return Settings(
        slskd_url="http://127.0.0.1:5030",
        slskd_api_key="secret-test-key",
        slskd_auto_start=False,
        slskd_start_timeout=2.0,
    )


@respx.mock
async def test_client_sends_api_key_and_enqueues_encoded_username(settings: Settings):
    route = respx.post("http://127.0.0.1:5030/api/v0/transfers/downloads/user%20name").mock(
        return_value=httpx.Response(201, json={"enqueued": []})
    )
    client = SlskdClient(settings)
    await client.enqueue_download("user name", [{"filename": r"Music\01.flac", "size": 12345}])

    assert route.called
    req = route.calls[0].request
    assert req.headers["X-API-Key"] == "secret-test-key"


@respx.mock
async def test_client_raises_auth_error_on_401(settings: Settings):
    respx.get("http://127.0.0.1:5030/api/v0/server").mock(
        return_value=httpx.Response(401, text="Unauthorized")
    )
    client = SlskdClient(settings)
    with pytest.raises(SlskdAuthError):
        await client.get_server_state()


@respx.mock
async def test_lifecycle_blocks_stop_when_downloads_active(settings: Settings):
    respx.get("http://127.0.0.1:5030/api/v0/transfers/downloads").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "username": "peer1",
                    "directories": [
                        {
                            "directory": r"Music\Album",
                            "files": [
                                {
                                    "id": "tx-1",
                                    "filename": r"Music\Album\01.flac",
                                    "size": 10_000_000,
                                    "bytesTransferred": 2_000_000,
                                    "percentComplete": 20.0,
                                    "averageSpeed": 500_000,
                                    "state": "InProgress",
                                }
                            ],
                        }
                    ],
                }
            ],
        )
    )
    stop_route = respx.delete("http://127.0.0.1:5030/api/v0/application").mock(
        return_value=httpx.Response(200)
    )

    mgr = SlskdLifecycleManager(settings, SlskdClient(settings))
    blocked = await mgr.stop_service(force=False)
    assert blocked["stopped"] is False
    assert blocked["blocked_by_active_downloads"] is True
    assert not stop_route.called

    forced = await mgr.stop_service(force=True)
    assert forced["stopped"] is True
    assert stop_route.called


@respx.mock
async def test_lifecycle_falls_back_to_local_sigterm_when_api_rejects_stop(monkeypatch, tmp_path):
    cfg = Settings(
        slskd_url="http://127.0.0.1:5030",
        slskd_api_key="k",
        slskd_auto_start=True,
        slskd_app_dir=str(tmp_path),
    )
    (tmp_path / "slskd-mcp.pid").write_text("98765", encoding="utf-8")

    respx.get("http://127.0.0.1:5030/api/v0/transfers/downloads").mock(
        return_value=httpx.Response(200, json=[])
    )
    respx.delete("http://127.0.0.1:5030/api/v0/application").mock(
        return_value=httpx.Response(401, text="Unauthorized")
    )

    killed: list[tuple[int, int]] = []
    monkeypatch.setattr("os.kill", lambda pid, sig: killed.append((pid, int(sig))))

    mgr = SlskdLifecycleManager(cfg, SlskdClient(cfg))
    res = await mgr.stop_service(force=False)
    assert res["stopped"] is True
    assert res["method"] == "local_sigterm"
    assert len(killed) == 1
    assert killed[0][0] == 98765
    assert not (tmp_path / "slskd-mcp.pid").exists()


@respx.mock
async def test_lifecycle_auto_starts_local_slskd_when_enabled(monkeypatch, tmp_path):
    fake_bin = tmp_path / "slskd"
    fake_bin.write_text("#!/bin/sh\n")
    fake_bin.chmod(0o755)

    cfg = Settings(
        slskd_url="http://127.0.0.1:5030",
        slskd_api_key="k",
        slskd_auto_start=True,
        slskd_bin=str(fake_bin),
        slskd_app_dir=str(tmp_path / "app"),
        slskd_start_timeout=3.0,
    )

    calls = {"count": 0}

    def side_effect(request):
        calls["count"] += 1
        if calls["count"] == 1:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"state": "Connected, LoggedIn", "isLoggedIn": True})

    respx.get("http://127.0.0.1:5030/api/v0/server").mock(side_effect=side_effect)

    mgr = SlskdLifecycleManager(cfg, SlskdClient(cfg))
    spawned = {"called": False}

    def fake_spawn() -> int:
        spawned["called"] = True
        return 4242

    monkeypatch.setattr(mgr, "_spawn_local_slskd", fake_spawn)

    res = await mgr.ensure_ready()
    assert spawned["called"] is True
    assert res["auto_started"] is True
    assert res["spawned_pid"] == 4242


@respx.mock
async def test_ensure_ready_errors_cleanly_when_auto_start_disabled(settings: Settings):
    respx.get("http://127.0.0.1:5030/api/v0/server").mock(
        side_effect=httpx.ConnectError("refused")
    )
    mgr = SlskdLifecycleManager(settings, SlskdClient(settings))
    with pytest.raises(SlskdConnectionError):
        await mgr.ensure_ready()


@respx.mock
async def test_client_retries_once_on_remote_protocol_error_and_formats_empty_exc(
    settings: Settings,
):
    calls = {"n": 0}

    def flaky_get(request):
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.RemoteProtocolError("Server disconnected without sending a response.")
        return httpx.Response(200, json={"state": "Connected, LoggedIn"})

    respx.get("http://127.0.0.1:5030/api/v0/server").mock(side_effect=flaky_get)
    client = SlskdClient(settings)
    state = await client.get_server_state()
    assert state["state"] == "Connected, LoggedIn"
    assert calls["n"] == 2

    respx.post("http://127.0.0.1:5030/api/v0/searches").mock(side_effect=httpx.ReadTimeout(""))
    with pytest.raises(SlskdConnectionError, match="ReadTimeout"):
        await client.start_search("test")


def test_flatten_downloads_classifies_states():
    raw = [
        {
            "username": "u1",
            "directories": [
                {
                    "directory": "d",
                    "files": [
                        {"id": "1", "filename": "a.flac", "state": "Completed, Succeeded"},
                        {"id": "2", "filename": "b.flac", "state": "Completed, Errored"},
                        {"id": "3", "filename": "c.flac", "state": "Queued, Remotely"},
                        {"id": "4", "filename": "d.flac", "state": "InProgress"},
                    ],
                }
            ],
        }
    ]
    buckets = {item.transfer_id: item.status_bucket for item in flatten_downloads(raw)}
    assert buckets == {"1": "completed", "2": "failed", "3": "queued", "4": "active"}
