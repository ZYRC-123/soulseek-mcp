"""End-to-end tool orchestration tests for SoulseekService and MCPServer registration."""

from __future__ import annotations

import httpx
import pytest
import respx

from soulseek_mcp.client import SlskdClient
from soulseek_mcp.config import Settings
from soulseek_mcp.lifecycle import SlskdLifecycleManager
from soulseek_mcp.server import SoulseekService, create_mcp_server


@pytest.fixture
def service() -> SoulseekService:
    settings = Settings(
        slskd_url="http://127.0.0.1:5030",
        slskd_api_key="test-key",
        slskd_auto_start=False,
        slskd_search_timeout=2.0,
    )
    client = SlskdClient(settings)
    lifecycle = SlskdLifecycleManager(settings, client)
    return SoulseekService(
        settings=settings,
        client=client,
        lifecycle=lifecycle,
        poll_interval=0.01,
        batch_pace_seconds=0.0,
    )


def _mock_server_ready():
    respx.get("http://127.0.0.1:5030/api/v0/server").mock(
        return_value=httpx.Response(
            200, json={"state": "Connected, LoggedIn", "isConnected": True, "isLoggedIn": True}
        )
    )


@respx.mock
async def test_search_and_download_candidate_flow(service: SoulseekService):
    _mock_server_ready()
    respx.post("http://127.0.0.1:5030/api/v0/searches").mock(
        return_value=httpx.Response(200, json={"id": "search-uuid-1"})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/search-uuid-1").mock(
        return_value=httpx.Response(200, json={"id": "search-uuid-1", "isComplete": True})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/search-uuid-1/responses").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "username": "audiophile",
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 1_500_000,
                    "files": [
                        {
                            "filename": r"Music\Nujabes - Modal Soul\01 Feather.flac",
                            "size": 28_000_000,
                            "bitDepth": 16,
                            "sampleRate": 44100,
                        },
                        {
                            "filename": r"Music\Nujabes - Modal Soul\cover.jpg",
                            "size": 300_000,
                        },
                    ],
                }
            ],
        )
    )
    delete_search = respx.delete("http://127.0.0.1:5030/api/v0/searches/search-uuid-1").mock(
        return_value=httpx.Response(204)
    )
    enqueue = respx.post("http://127.0.0.1:5030/api/v0/transfers/downloads/audiophile").mock(
        return_value=httpx.Response(201, json={"enqueued": []})
    )

    search_res = await service.search_music("Nujabes Modal Soul", mode="album")
    assert search_res["returned_candidates"] == 1
    assert delete_search.called
    cid = search_res["candidates"][0]["candidate_id"]
    assert cid == "s1-c1"

    dl_res = await service.download_candidate(candidate_id=cid, include_extras=True)
    assert dl_res["enqueued"] is True
    assert dl_res["file_count"] == 2
    assert enqueue.called


@respx.mock
async def test_batch_preview_then_enqueue_with_backup(service: SoulseekService):
    _mock_server_ready()
    respx.post("http://127.0.0.1:5030/api/v0/searches").mock(
        return_value=httpx.Response(200, json={"id": "s-batch"})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/s-batch").mock(
        return_value=httpx.Response(200, json={"id": "s-batch", "isComplete": True})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/s-batch/responses").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "username": "peer_primary",
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 2_000_000,
                    "files": [{"filename": r"M\Song A.mp3", "size": 5_000_000, "bitRate": 320}],
                },
                {
                    "username": "peer_backup",
                    "hasFreeUploadSlot": True,
                    "queueLength": 2,
                    "uploadSpeed": 1_000_000,
                    "files": [{"filename": r"M\Song A.flac", "size": 25_000_000}],
                },
            ],
        )
    )
    respx.delete("http://127.0.0.1:5030/api/v0/searches/s-batch").mock(
        return_value=httpx.Response(204)
    )
    backup_enqueue = respx.post(
        "http://127.0.0.1:5030/api/v0/transfers/downloads/peer_backup"
    ).mock(return_value=httpx.Response(201, json={}))

    preview = await service.batch_search_playlist(["Song A"], mode="track", auto_enqueue=False)
    assert preview["auto_enqueued"] is False
    assert preview["matched_count"] == 1
    assert not backup_enqueue.called

    confirm = await service.enqueue_batch(preview["batch_id"], indices=[1], use_backup=[1])
    assert confirm["enqueued_count"] == 1
    assert backup_enqueue.called


@respx.mock
async def test_manage_download_cancels_and_finds_alternative_peer(service: SoulseekService):
    _mock_server_ready()
    respx.get("http://127.0.0.1:5030/api/v0/transfers/downloads").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "username": "stuck_peer",
                    "directories": [
                        {
                            "directory": r"Music\Aphex Twin",
                            "files": [
                                {
                                    "id": "tx-stuck",
                                    "filename": r"Music\Aphex Twin\01 Xtal.flac",
                                    "size": 20_000_000,
                                    "state": "Completed, TimedOut",
                                }
                            ],
                        }
                    ],
                }
            ],
        )
    )
    cancel_route = respx.delete(
        "http://127.0.0.1:5030/api/v0/transfers/downloads/stuck_peer/tx-stuck"
    ).mock(return_value=httpx.Response(204))
    respx.post("http://127.0.0.1:5030/api/v0/searches").mock(
        return_value=httpx.Response(200, json={"id": "s-retry"})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/s-retry").mock(
        return_value=httpx.Response(200, json={"id": "s-retry", "isComplete": True})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/s-retry/responses").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "username": "stuck_peer",
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 3_000_000,
                    "files": [{"filename": r"Music\01 Xtal.flac", "size": 20_000_000}],
                },
                {
                    "username": "fresh_peer",
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 1_200_000,
                    "files": [{"filename": r"Music\01 Xtal.flac", "size": 20_000_000}],
                },
            ],
        )
    )
    respx.delete("http://127.0.0.1:5030/api/v0/searches/s-retry").mock(
        return_value=httpx.Response(204)
    )

    res = await service.manage_download(
        "stuck_peer",
        "tx-stuck",
        remove=True,
        find_alternative=True,
        mode="track",
    )
    assert cancel_route.called
    alt_candidates = res["alternative_search"]["candidates"]
    assert len(alt_candidates) == 1
    assert alt_candidates[0]["username"] == "fresh_peer"


@respx.mock
async def test_manage_download_two_pass_remove_on_slskd_026_quirk(service: SoulseekService):
    """slskd 0.26 leaves active transfers as Completed, Cancelled on first DELETE ?remove=true."""
    _mock_server_ready()
    downloads_calls = {"n": 0}

    def downloads_side_effect(request):
        downloads_calls["n"] += 1
        if downloads_calls["n"] == 1:
            return httpx.Response(
                200,
                json=[
                    {
                        "username": "p1",
                        "directories": [
                            {
                                "directory": "d",
                                "files": [
                                    {
                                        "id": "tx-1",
                                        "filename": "d\\track.mp3",
                                        "state": "Completed, Cancelled",
                                    }
                                ],
                            }
                        ],
                    }
                ],
            )
        return httpx.Response(200, json=[])

    respx.get("http://127.0.0.1:5030/api/v0/transfers/downloads").mock(
        side_effect=downloads_side_effect
    )
    delete_route = respx.delete("http://127.0.0.1:5030/api/v0/transfers/downloads/p1/tx-1").mock(
        return_value=httpx.Response(204)
    )

    res = await service.manage_download("p1", "tx-1", remove=True, find_alternative=False)
    assert res["cancelled"] is True
    assert res["removed"] is True
    assert delete_route.call_count == 2


@respx.mock
async def test_download_candidate_returns_structured_error_on_slskd_500(service: SoulseekService):
    _mock_server_ready()
    respx.post("http://127.0.0.1:5030/api/v0/transfers/downloads/offline_peer").mock(
        return_value=httpx.Response(500, text="The wait timed out after 5000 milliseconds")
    )

    res = await service.download_candidate(
        username="offline_peer",
        files=[{"filename": "a.mp3", "size": 1000}],
    )
    assert res["enqueued"] is False
    assert "500" in res["error"]
    assert "timed out" in res["error"]


@respx.mock
async def test_batch_search_prefers_distinct_peers_for_primary_and_backup(
    service: SoulseekService,
):
    _mock_server_ready()
    respx.post("http://127.0.0.1:5030/api/v0/searches").mock(
        return_value=httpx.Response(200, json={"id": "s-div"})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/s-div").mock(
        return_value=httpx.Response(200, json={"id": "s-div", "isComplete": True})
    )
    respx.get("http://127.0.0.1:5030/api/v0/searches/s-div/responses").mock(
        return_value=httpx.Response(
            200,
            json=[
                {
                    "username": "dominant_peer",
                    "hasFreeUploadSlot": True,
                    "queueLength": 0,
                    "uploadSpeed": 5_000_000,
                    "files": [
                        {"filename": r"M\Song A (v1).mp3", "size": 5_000_000, "bitRate": 320},
                        {"filename": r"M\Song A (v2).mp3", "size": 5_000_000, "bitRate": 320},
                    ],
                },
                {
                    "username": "second_peer",
                    "hasFreeUploadSlot": True,
                    "queueLength": 1,
                    "uploadSpeed": 1_000_000,
                    "files": [
                        {"filename": r"M\Song A.mp3", "size": 5_000_000, "bitRate": 320},
                    ],
                },
            ],
        )
    )
    respx.delete("http://127.0.0.1:5030/api/v0/searches/s-div").mock(
        return_value=httpx.Response(204)
    )

    preview = await service.batch_search_playlist(["Song A"], mode="track", auto_enqueue=False)
    item = preview["items"][0]
    assert item["primary"]["username"] == "dominant_peer"
    assert item["backup"]["username"] == "second_peer"


async def test_get_candidate_files_uses_cache_without_network_and_partial_download(
    service: SoulseekService,
):
    with respx.mock:
        _mock_server_ready()
        respx.post("http://127.0.0.1:5030/api/v0/searches").mock(
            return_value=httpx.Response(200, json={"id": "s-big"})
        )
        respx.get("http://127.0.0.1:5030/api/v0/searches/s-big").mock(
            return_value=httpx.Response(200, json={"id": "s-big", "isComplete": True})
        )
        respx.get("http://127.0.0.1:5030/api/v0/searches/s-big/responses").mock(
            return_value=httpx.Response(
                200,
                json=[
                    {
                        "username": "collector",
                        "hasFreeUploadSlot": True,
                        "queueLength": 0,
                        "uploadSpeed": 2_000_000,
                        "files": [
                            {
                                "filename": rf"Music\BigAlbum\{i:02d} Track {i}.flac",
                                "size": 20_000_000,
                                "length": 200 + i,
                                "bitDepth": 16,
                                "sampleRate": 44100,
                            }
                            for i in range(1, 9)
                        ]
                        + [{"filename": r"Music\BigAlbum\cover.jpg", "size": 400_000}],
                    }
                ],
            )
        )
        respx.delete("http://127.0.0.1:5030/api/v0/searches/s-big").mock(
            return_value=httpx.Response(204)
        )

        search_res = await service.search_music("BigAlbum", mode="album")
        assert search_res["candidates"][0]["has_more_tracks"] is True
        cid = search_res["candidates"][0]["candidate_id"]

    # Outside respx.mock (zero network mocks active): get_candidate_files MUST succeed from cache!
    cached = await service.get_candidate_files(cid, include_extras=True)
    assert cached["found"] is True
    assert cached["audio_count"] == 8
    assert cached["extras_count"] == 1
    assert cached["total_files"] == 9
    assert cached["files"][0]["index"] == 1
    assert cached["files"][8]["basename"] == "cover.jpg"

    missing = await service.get_candidate_files("s999-c999")
    assert missing["found"] is False
    assert "error" in missing

    # Partial download by indices + filenames
    with respx.mock:
        _mock_server_ready()
        enqueue_route = respx.post(
            "http://127.0.0.1:5030/api/v0/transfers/downloads/collector"
        ).mock(return_value=httpx.Response(201, json={"enqueued": []}))

        partial = await service.download_candidate(
            candidate_id=cid,
            indices=[2, 5],
            filenames=["cover.jpg"],
        )
        assert partial["enqueued"] is True
        assert partial["partial"] is True
        assert partial["file_count"] == 3
        assert partial["total_candidate_files"] == 9
        assert partial["selected_files"] == ["02 Track 2.flac", "05 Track 5.flac", "cover.jpg"]
        assert enqueue_route.called
        sent_body = enqueue_route.calls[0].request.content.decode("utf-8")
        assert "02 Track 2.flac" in sent_body
        assert "05 Track 5.flac" in sent_body
        assert "cover.jpg" in sent_body
        assert "01 Track 1.flac" not in sent_body

        # Out-of-range indices should fail cleanly without calling slskd
        bad = await service.download_candidate(candidate_id=cid, indices=[999])
        assert bad["enqueued"] is False
        assert bad["unmatched_indices"] == [999]
        assert enqueue_route.call_count == 1


@respx.mock
async def test_browse_user_directory_success_and_error_handling(service: SoulseekService):
    _mock_server_ready()
    respx.get("http://127.0.0.1:5030/api/v0/users/good_peer/browse").mock(
        return_value=httpx.Response(
            200,
            json={
                "directories": [
                    {
                        "name": r"Music\Jazz\Miles Davis",
                        "files": [
                            {
                                "filename": "01 So What.flac",
                                "size": 35_000_000,
                                "length": 562,
                                "bitDepth": 16,
                                "sampleRate": 44100,
                            }
                        ],
                    },
                    {
                        "name": r"Music\Pop\Other",
                        "files": [{"filename": "01 Pop.mp3", "size": 5_000_000}],
                    },
                ]
            },
        )
    )

    ok = await service.browse_user_directory("good_peer", directory_prefix="Music/Jazz", limit=50)
    assert ok["browsed"] is True
    assert ok["returned_files"] == 1
    assert ok["files"][0]["filename"] == r"Music\Jazz\Miles Davis\01 So What.flac"

    # Peer timeout -> clear message
    respx.get("http://127.0.0.1:5030/api/v0/users/slow_peer/browse").mock(
        return_value=httpx.Response(504, text="The operation timed out")
    )
    timed_out = await service.browse_user_directory("slow_peer")
    assert timed_out["browsed"] is False
    assert "timed out" in timed_out["error"].lower()

    # Peer rejected/denied -> clear message
    respx.get("http://127.0.0.1:5030/api/v0/users/private_peer/browse").mock(
        return_value=httpx.Response(500, text="Browse request rejected by user")
    )
    rejected = await service.browse_user_directory("private_peer")
    assert rejected["browsed"] is False
    assert "rejected" in rejected["error"].lower()


async def test_mcp_server_registers_all_expected_tools(service: SoulseekService):
    mcp = create_mcp_server(service)
    tools = await mcp.list_tools()
    tool_names = {t.name for t in tools}
    assert tool_names == {
        "service_status",
        "stop_service",
        "search_music",
        "get_candidate_files",
        "download_candidate",
        "browse_user_directory",
        "batch_search_playlist",
        "enqueue_batch",
        "get_downloads",
        "manage_download",
    }
    assert "get_candidate_files" in (mcp.instructions or "")
    assert "indices" in (mcp.instructions or "")
    assert "filenames" in (mcp.instructions or "")
