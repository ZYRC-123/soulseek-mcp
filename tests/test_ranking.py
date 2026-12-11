"""Unit tests for search clustering, format-neutral ranking, and CandidateStore."""

from __future__ import annotations

from soulseek_mcp.ranking import (
    BatchMatchEntry,
    CandidateStore,
    rank_search_responses,
    split_remote_path,
)


def _make_peer_response(
    username: str,
    files: list[dict],
    *,
    free_slot: bool = True,
    queue_length: int = 0,
    upload_speed: int = 500_000,
) -> dict:
    return {
        "username": username,
        "hasFreeUploadSlot": free_slot,
        "queueLength": queue_length,
        "uploadSpeed": upload_speed,
        "files": files,
    }


def test_split_remote_path_handles_windows_and_unix():
    assert split_remote_path(r"@@music\Ryuichi Sakamoto\1983 - Merry Christmas\01.flac") == (
        r"@@music\Ryuichi Sakamoto\1983 - Merry Christmas",
        "01.flac",
    )
    assert split_remote_path("/music/album/01.mp3") == ("/music/album", "01.mp3")
    assert split_remote_path("track.flac") == ("", "track.flac")


def test_format_neutral_ranking_prioritizes_availability_over_format():
    """With format_filter='any', a fast free-slot MP3 album beats a long-queue FLAC album."""
    mp3_peer = _make_peer_response(
        "fast_mp3_peer",
        [
            {
                "filename": rf"Music\Boards of Canada - Geogaddi\0{i} Track.mp3",
                "size": 8_000_000,
                "bitRate": 320,
                "isLocked": False,
            }
            for i in range(1, 7)
        ],
        free_slot=True,
        queue_length=0,
        upload_speed=2_000_000,
    )
    slow_flac_peer = _make_peer_response(
        "slow_flac_peer",
        [
            {
                "filename": rf"Music\Boards of Canada - Geogaddi\0{i} Track.flac",
                "size": 30_000_000,
                "bitDepth": 16,
                "sampleRate": 44100,
                "isLocked": False,
            }
            for i in range(1, 7)
        ],
        free_slot=False,
        queue_length=80,
        upload_speed=150_000,
    )

    ranked = rank_search_responses(
        [slow_flac_peer, mp3_peer],
        query="Boards of Canada Geogaddi",
        mode="album",
        format_filter="any",
    )

    assert len(ranked) == 2
    assert ranked[0].username == "fast_mp3_peer"
    assert ranked[0].format_summary == "MP3 320kbps"
    assert ranked[1].username == "slow_flac_peer"
    assert ranked[1].format_summary == "FLAC 16-bit/44.1kHz"


def test_format_filter_and_locked_file_exclusion():
    peer = _make_peer_response(
        "collector",
        [
            {
                "filename": r"Music\Album\01 Locked.flac",
                "size": 30_000_000,
                "isLocked": True,
            },
            {
                "filename": r"Music\Album\02 Open.flac",
                "size": 25_000_000,
                "bitDepth": 24,
                "sampleRate": 96000,
                "isLocked": False,
            },
            {
                "filename": r"Music\Album\cover.jpg",
                "size": 500_000,
                "isLocked": False,
            },
            {
                "filename": r"Music\MP3Album\01 Song.mp3",
                "size": 7_000_000,
                "bitRate": 320,
                "isLocked": False,
            },
        ],
    )

    flac_only = rank_search_responses([peer], query="Album", mode="album", format_filter="flac")
    assert len(flac_only) == 1
    assert len(flac_only[0].audio_files) == 1
    assert len(flac_only[0].extra_files) == 1
    assert flac_only[0].format_summary == "FLAC 24-bit/96kHz"
    assert len(flac_only[0].files_for_download(include_extras=True)) == 2
    assert len(flac_only[0].files_for_download(include_extras=False)) == 1

    mp3_320 = rank_search_responses([peer], query="Song", mode="track", format_filter="mp3_320")
    assert len(mp3_320) == 1
    assert mp3_320[0].title == "01 Song.mp3"


def test_exclude_users_skips_failed_peer():
    bad = _make_peer_response(
        "BadPeer",
        [{"filename": r"Music\Track.flac", "size": 20_000_000, "isLocked": False}],
        free_slot=True,
    )
    good = _make_peer_response(
        "GoodPeer",
        [{"filename": r"Music\Track.flac", "size": 20_000_000, "isLocked": False}],
        free_slot=True,
    )
    ranked = rank_search_responses(
        [bad, good],
        query="Track",
        mode="track",
        exclude_users={"badpeer"},
    )
    assert [c.username for c in ranked] == ["GoodPeer"]


def test_candidate_store_ids_and_batch_eviction():
    store = CandidateStore(max_candidates=2, max_batches=1)
    p = _make_peer_response(
        "u1",
        [
            {"filename": r"A\1.mp3", "size": 1000},
            {"filename": r"A\2.mp3", "size": 1000},
            {"filename": r"A\3.mp3", "size": 1000},
        ],
    )
    cands = rank_search_responses(
        [p], query="A", mode="track", limit=3, search_prefix=store.next_search_prefix()
    )
    store.save_candidates(cands)
    # Bounded to 2 most recent candidates
    assert store.get_candidate("s1-c1") is None
    assert store.get_candidate("s1-c2") is not None
    assert store.get_candidate("s1-c3") is not None

    b1 = store.save_batch([BatchMatchEntry(index=1, query="q1", primary=cands[1], backup=None)])
    b2 = store.save_batch([BatchMatchEntry(index=1, query="q2", primary=cands[2], backup=None)])
    assert store.get_batch(b1) is None
    assert store.get_batch(b2) is not None
