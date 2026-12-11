"""MCP server exposing AI-first Soulseek tools powered by slskd."""

from __future__ import annotations

import asyncio
import contextlib
import re
import time
from typing import Any, Literal

from mcp.server.mcpserver import MCPServer

from soulseek_mcp.client import (
    SlskdClient,
    SlskdConnectionError,
    SlskdError,
    flatten_downloads,
)
from soulseek_mcp.config import Settings
from soulseek_mcp.lifecycle import SlskdLifecycleManager
from soulseek_mcp.ranking import (
    BatchMatchEntry,
    CandidateStore,
    rank_search_responses,
    split_remote_path,
)

_EXT_SUFFIX_RE = re.compile(r"\.[a-zA-Z0-9]{2,5}$")
_TRACK_NUM_RE = re.compile(r"^\s*\d{1,3}\s*[-._)\]]\s*")
_SEP_RE = re.compile(r"[\[\](){}_\-]+")
_EMBEDDED_TRACK_NUM_RE = re.compile(r"\b0?\d{1,2}\b")


def _derive_retry_query(filename: str, directory: str, mode: str) -> str:
    """Best-effort query derivation from a failed Soulseek path when retry_query is omitted."""
    if mode == "album" and directory:
        _, folder = split_remote_path(directory)
        cleaned = _SEP_RE.sub(" ", folder or directory)
        return " ".join(cleaned.split())

    _, base = split_remote_path(filename)
    stem = _EXT_SUFFIX_RE.sub("", base)
    stem = _TRACK_NUM_RE.sub("", stem)
    cleaned = _SEP_RE.sub(" ", stem)
    # Strip standalone 1-2 digit track numbers (e.g. "aphex twin 01 xtal") while keeping years
    tokens = [t for t in cleaned.split() if not _EMBEDDED_TRACK_NUM_RE.fullmatch(t)]
    return " ".join(tokens) if tokens else " ".join(cleaned.split())


class SoulseekService:
    """Stateful coordinator shared by all MCP tool handlers."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: SlskdClient | None = None,
        lifecycle: SlskdLifecycleManager | None = None,
        store: CandidateStore | None = None,
        *,
        poll_interval: float = 0.6,
        batch_pace_seconds: float = 0.3,
    ) -> None:
        self.settings = settings or Settings()
        self.client = client or SlskdClient(self.settings)
        self.lifecycle = lifecycle or SlskdLifecycleManager(self.settings, self.client)
        self.store = store or CandidateStore()
        self._poll_interval = poll_interval
        self._batch_pace_seconds = batch_pace_seconds

    async def service_status(self, *, auto_start: bool = False) -> dict[str, Any]:
        try:
            return await self.lifecycle.get_status(auto_start=auto_start)
        except SlskdError as exc:
            return {"reachable": False, "error": str(exc)}

    async def stop_service(self, *, force: bool = False) -> dict[str, Any]:
        try:
            return await self.lifecycle.stop_service(force=force)
        except SlskdError as exc:
            return {"stopped": False, "error": str(exc)}

    async def _run_raw_search(
        self, query: str, wait_seconds: float
    ) -> tuple[list[dict[str, Any]], bool]:
        """Start a slskd search, wait for completion/timeout, fetch responses, and clean up."""
        timeout_ms = max(2000, int(wait_seconds * 1000))
        created = await self.client.start_search(query, search_timeout_ms=timeout_ms)
        search_id = str(created.get("id") or "")
        if not search_id:
            raise SlskdError("slskd did not return a search id.")

        completed = False
        deadline = time.monotonic() + max(1.0, wait_seconds)
        try:
            while time.monotonic() < deadline:
                state_obj = await self.client.get_search(search_id, include_responses=False)
                if state_obj.get("isComplete"):
                    completed = True
                    break
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                await asyncio.sleep(min(self._poll_interval, remaining))

            if not completed:
                with contextlib.suppress(SlskdError):
                    await self.client.stop_search(search_id)

            responses = await self.client.get_search_responses(search_id)
            return responses, completed
        finally:
            with contextlib.suppress(SlskdError):
                await self.client.delete_search(search_id)

    async def search_music(
        self,
        query: str,
        *,
        mode: Literal["album", "track"] = "album",
        format_filter: str = "any",
        min_bitrate: int | None = None,
        limit: int = 8,
        wait_seconds: float | None = None,
        exclude_users: list[str] | None = None,
    ) -> dict[str, Any]:
        cleaned_query = query.strip()
        if not cleaned_query:
            return {"error": "query must not be empty."}

        try:
            ready_info = await self.lifecycle.ensure_ready()
            effective_wait = (
                float(wait_seconds)
                if wait_seconds is not None
                else float(self.settings.slskd_search_timeout)
            )
            responses, completed = await self._run_raw_search(cleaned_query, effective_wait)
        except SlskdError as exc:
            return {"query": cleaned_query, "returned_candidates": 0, "error": str(exc)}

        prefix = self.store.next_search_prefix()
        ranked = rank_search_responses(
            responses,
            query=cleaned_query,
            mode=mode,
            format_filter=format_filter,
            min_bitrate=min_bitrate,
            exclude_users=set(exclude_users or []),
            limit=max(1, min(limit, 25)),
            max_per_user=2 if mode == "track" else None,
            search_prefix=prefix,
        )
        self.store.save_candidates(ranked)

        return {
            "query": cleaned_query,
            "mode": mode,
            "format_filter": format_filter,
            "auto_started_slskd": bool(ready_info.get("auto_started")),
            "search_completed": completed,
            "raw_peer_responses": len(responses),
            "returned_candidates": len(ranked),
            "candidates": [c.to_summary_dict() for c in ranked],
            "next_step": (
                "Call download_candidate(candidate_id=...) to enqueue a chosen candidate."
                if ranked
                else "No matching results found. Try broader keywords, relaxing format_filter, "
                "or increasing wait_seconds."
            ),
        }

    async def download_candidate(
        self,
        *,
        candidate_id: str | None = None,
        include_extras: bool = True,
        username: str | None = None,
        files: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        try:
            await self.lifecycle.ensure_ready()

            if candidate_id:
                cand = self.store.get_candidate(candidate_id)
                if cand is None:
                    return {
                        "enqueued": False,
                        "error": (
                            f"Unknown or expired candidate_id '{candidate_id}'. "
                            "Run search_music again to obtain a fresh candidate_id."
                        ),
                    }
                file_payload = cand.files_for_download(include_extras=include_extras)
                await self.client.enqueue_download(cand.username, file_payload)
                total_bytes = sum(int(f.get("size", 0)) for f in file_payload)
                return {
                    "enqueued": True,
                    "candidate_id": cand.candidate_id,
                    "username": cand.username,
                    "title": cand.title,
                    "mode": cand.mode,
                    "format": cand.format_summary,
                    "file_count": len(file_payload),
                    "total_size_mb": round(total_bytes / (1024 * 1024), 2),
                    "web_ui_url": self.settings.slskd_url,
                }

            if username and files:
                await self.client.enqueue_download(username, files)
                total_bytes = sum(int(f.get("size", 0)) for f in files)
                return {
                    "enqueued": True,
                    "username": username,
                    "file_count": len(files),
                    "total_size_mb": round(total_bytes / (1024 * 1024), 2),
                    "web_ui_url": self.settings.slskd_url,
                }
        except SlskdError as exc:
            return {
                "enqueued": False,
                "candidate_id": candidate_id,
                "username": username,
                "error": str(exc),
                "hint": "The peer may be offline or timed out; try an alternative candidate.",
            }

        return {
            "enqueued": False,
            "error": "Provide either candidate_id (from search_music) or both username and files.",
        }

    async def batch_search_playlist(
        self,
        queries: list[str],
        *,
        mode: Literal["track", "album"] = "track",
        format_filter: str = "any",
        min_bitrate: int | None = None,
        wait_seconds: float = 8.0,
        auto_enqueue: bool = False,
        include_extras: bool = True,
    ) -> dict[str, Any]:
        cleaned = [q.strip() for q in queries if q and q.strip()]
        if not cleaned:
            return {"error": "queries must contain at least one non-empty item."}
        if len(cleaned) > 50:
            return {
                "error": "Batch size is capped at 50 items per call to respect P2P rate limits."
            }

        try:
            ready_info = await self.lifecycle.ensure_ready()
        except SlskdError as exc:
            return {"error": str(exc), "total_queries": len(cleaned), "matched_count": 0}

        entries: list[BatchMatchEntry] = []

        for idx, query in enumerate(cleaned, start=1):
            try:
                responses, _ = await self._run_raw_search(query, wait_seconds)
            except SlskdError:
                entries.append(BatchMatchEntry(index=idx, query=query, primary=None, backup=None))
                continue
            prefix = self.store.next_search_prefix()
            ranked = rank_search_responses(
                responses,
                query=query,
                mode=mode,
                format_filter=format_filter,
                min_bitrate=min_bitrate,
                limit=2,
                max_per_user=1,
                search_prefix=prefix,
            )
            primary = ranked[0] if len(ranked) >= 1 else None
            backup = ranked[1] if len(ranked) >= 2 else None
            entries.append(
                BatchMatchEntry(index=idx, query=query, primary=primary, backup=backup)
            )
            if idx < len(cleaned) and self._batch_pace_seconds > 0:
                await asyncio.sleep(self._batch_pace_seconds)

        batch_id = self.store.save_batch(entries)
        matched_count = sum(1 for e in entries if e.primary is not None)
        unmatched = [e.query for e in entries if e.primary is None]

        result: dict[str, Any] = {
            "batch_id": batch_id,
            "mode": mode,
            "format_filter": format_filter,
            "auto_started_slskd": bool(ready_info.get("auto_started")),
            "total_queries": len(entries),
            "matched_count": matched_count,
            "unmatched_queries": unmatched,
            "items": [e.to_preview_dict() for e in entries],
        }

        if auto_enqueue:
            enqueued_report = await self.enqueue_batch(
                batch_id=batch_id, include_extras=include_extras
            )
            result["auto_enqueued"] = True
            result["enqueue_report"] = enqueued_report
        else:
            result["auto_enqueued"] = False
            result["next_step"] = (
                f"Review the matched preview above with the user, then call "
                f"enqueue_batch(batch_id='{batch_id}') to start downloading."
            )

        return result

    async def enqueue_batch(
        self,
        batch_id: str,
        *,
        indices: list[int] | None = None,
        use_backup: list[int] | None = None,
        include_extras: bool = True,
    ) -> dict[str, Any]:
        entries = self.store.get_batch(batch_id)
        if entries is None:
            return {
                "enqueued_count": 0,
                "error": f"Unknown or expired batch_id '{batch_id}'.",
            }

        try:
            await self.lifecycle.ensure_ready()
        except SlskdError as exc:
            return {"enqueued_count": 0, "batch_id": batch_id, "error": str(exc)}

        selected_set = set(indices) if indices is not None else None
        backup_set = set(use_backup or [])
        outcomes: list[dict[str, Any]] = []
        enqueued_count = 0

        for entry in entries:
            if selected_set is not None and entry.index not in selected_set:
                continue
            cand = entry.backup if (entry.index in backup_set and entry.backup) else entry.primary
            if cand is None:
                outcomes.append(
                    {
                        "index": entry.index,
                        "query": entry.query,
                        "enqueued": False,
                        "reason": "No matched candidate available",
                    }
                )
                continue
            try:
                file_payload = cand.files_for_download(include_extras=include_extras)
                await self.client.enqueue_download(cand.username, file_payload)
                enqueued_count += 1
                outcomes.append(
                    {
                        "index": entry.index,
                        "query": entry.query,
                        "enqueued": True,
                        "candidate_id": cand.candidate_id,
                        "username": cand.username,
                        "title": cand.title,
                        "file_count": len(file_payload),
                    }
                )
            except SlskdError as exc:
                outcomes.append(
                    {
                        "index": entry.index,
                        "query": entry.query,
                        "enqueued": False,
                        "reason": str(exc),
                    }
                )

        return {
            "batch_id": batch_id,
            "enqueued_count": enqueued_count,
            "outcomes": outcomes,
            "web_ui_url": self.settings.slskd_url,
        }

    async def get_downloads(
        self,
        *,
        state_filter: Literal["all", "active", "queued", "failed", "completed"] = "all",
        limit: int = 50,
    ) -> dict[str, Any]:
        try:
            raw = await self.client.get_downloads()
        except SlskdConnectionError:
            return {
                "reachable": False,
                "message": "slskd is currently stopped or unreachable; no active transfers.",
                "summary": {"active": 0, "queued": 0, "completed": 0, "failed": 0},
                "transfers": [],
            }

        transfers = flatten_downloads(raw)
        summary = {"active": 0, "queued": 0, "completed": 0, "failed": 0}
        for item in transfers:
            summary[item.status_bucket] = summary.get(item.status_bucket, 0) + 1

        filtered = (
            transfers
            if state_filter == "all"
            else [t for t in transfers if t.status_bucket == state_filter]
        )
        # Show failed and active transfers first for quick troubleshooting
        priority = {"failed": 0, "active": 1, "queued": 2, "completed": 3}
        filtered.sort(key=lambda t: (priority.get(t.status_bucket, 9), t.username, t.filename))

        capped = filtered[: max(1, min(limit, 200))]
        return {
            "reachable": True,
            "state_filter": state_filter,
            "summary": summary,
            "total_matching": len(filtered),
            "returned": len(capped),
            "transfers": [t.to_dict() for t in capped],
            "web_ui_url": self.settings.slskd_url,
        }

    async def manage_download(
        self,
        username: str,
        transfer_id: str,
        *,
        remove: bool = True,
        find_alternative: bool = False,
        retry_query: str | None = None,
        mode: Literal["track", "album"] = "track",
        format_filter: str = "any",
        auto_enqueue_alternative: bool = False,
    ) -> dict[str, Any]:
        try:
            await self.lifecycle.ensure_ready()

            # Look up the transfer before cancelling so we can derive a retry query if needed
            existing_filename = ""
            existing_directory = ""
            if find_alternative and not retry_query:
                raw = await self.client.get_downloads()
                for item in flatten_downloads(raw):
                    if item.username == username and item.transfer_id == transfer_id:
                        existing_filename = item.filename
                        existing_directory = item.directory
                        break

            await self.client.cancel_download(username, transfer_id, remove=remove)

            # In slskd 0.26+, cancelling an active/requested transfer with remove=true first
            # transitions it to "Completed, Cancelled" and leaves it in the list; a follow-up
            # DELETE with remove=true actually removes it.
            actually_removed = False
            if remove:
                still_present = False
                with contextlib.suppress(SlskdError):
                    raw_after = await self.client.get_downloads()
                    still_present = any(
                        t.username == username and t.transfer_id == transfer_id
                        for t in flatten_downloads(raw_after)
                    )
                if still_present:
                    await asyncio.sleep(min(0.6, max(0.05, self._poll_interval)))
                    with contextlib.suppress(SlskdError):
                        await self.client.cancel_download(username, transfer_id, remove=True)
                    with contextlib.suppress(SlskdError):
                        raw_final = await self.client.get_downloads()
                        still_present = any(
                            t.username == username and t.transfer_id == transfer_id
                            for t in flatten_downloads(raw_final)
                        )
                actually_removed = not still_present
        except SlskdError as exc:
            return {
                "cancelled": False,
                "removed": False,
                "username": username,
                "transfer_id": transfer_id,
                "error": str(exc),
            }

        result: dict[str, Any] = {
            "cancelled": True,
            "removed": actually_removed if remove else False,
            "username": username,
            "transfer_id": transfer_id,
        }

        if not find_alternative:
            return result

        effective_query = (retry_query or "").strip() or _derive_retry_query(
            existing_filename, existing_directory, mode
        )
        if not effective_query:
            result["alternative_search"] = {
                "error": (
                    "Could not infer a search query from the cancelled transfer. "
                    "Pass retry_query explicitly to search for an alternative peer."
                )
            }
            return result

        alt_search = await self.search_music(
            effective_query,
            mode=mode,
            format_filter=format_filter,
            limit=5,
            exclude_users=[username],
        )
        result["alternative_search"] = alt_search

        if auto_enqueue_alternative and alt_search.get("candidates"):
            best_id = alt_search["candidates"][0]["candidate_id"]
            result["auto_enqueued_alternative"] = await self.download_candidate(
                candidate_id=best_id
            )

        return result


def create_mcp_server(service: SoulseekService | None = None) -> MCPServer:
    """Build and wire the MCPServer instance."""
    svc = service or SoulseekService()
    mcp = MCPServer(
        "soulseek-mcp",
        instructions=(
            "AI-first Soulseek assistant backed by slskd. "
            "Use search_music to find ranked album/track candidates (default ranking is "
            "format-neutral and prioritizes free upload slots, short queues, speed, and "
            "completeness; pass format_filter only when the user asks for a specific format). "
            "Use download_candidate with a candidate_id to enqueue downloads. "
            "For playlists or multiple items, use batch_search_playlist (preview by default) "
            "followed by enqueue_batch after user confirmation unless the user asked to "
            "download immediately."
        ),
    )

    @mcp.tool()
    async def service_status(auto_start: bool = False) -> dict[str, Any]:
        """Check slskd reachability, Soulseek login status, Web UI URL, and download counts.

        Args:
            auto_start: If True and SLSKD_AUTO_START is enabled, launch local slskd if stopped.
        """
        return await svc.service_status(auto_start=auto_start)

    @mcp.tool()
    async def stop_service(force: bool = False) -> dict[str, Any]:
        """Gracefully stop the slskd daemon.

        Refuses to stop while active or queued downloads exist unless force=True.
        """
        return await svc.stop_service(force=force)

    @mcp.tool()
    async def search_music(
        query: str,
        mode: Literal["album", "track"] = "album",
        format_filter: str = "any",
        min_bitrate: int | None = None,
        limit: int = 8,
        wait_seconds: float | None = None,
        exclude_users: list[str] | None = None,
    ) -> dict[str, Any]:
        """Search Soulseek and return ranked, compact album or track candidates.

        Automatically ensures local slskd is running (when SLSKD_AUTO_START=true), waits for peer
        responses, clusters album directories, and ranks by availability (free upload slot, queue
        length, speed) and completeness without imposing a fixed audio format bias.

        Args:
            query: Artist, album, or track search string.
            mode: "album" clusters files by peer folder; "track" ranks individual audio files.
            format_filter: "any" (default), "lossless", "lossy", "flac", "mp3", "mp3_320", "wav",
                or comma-separated extensions like "flac,wav".
            min_bitrate: Optional minimum bitrate in kbps (e.g. 320).
            limit: Maximum ranked candidates to return (1-25, default 8).
            wait_seconds: Seconds to collect P2P search responses (default from config, ~12s).
            exclude_users: Optional list of peer usernames to exclude.
        """
        return await svc.search_music(
            query,
            mode=mode,
            format_filter=format_filter,
            min_bitrate=min_bitrate,
            limit=limit,
            wait_seconds=wait_seconds,
            exclude_users=exclude_users,
        )

    @mcp.tool()
    async def download_candidate(
        candidate_id: str | None = None,
        include_extras: bool = True,
        username: str | None = None,
        files: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Enqueue a ranked candidate (entire album folder or single track) for download in slskd.

        Args:
            candidate_id: Short ID returned by search_music (e.g. "s1-c1"). Preferred.
            include_extras: When downloading an album, also include cover art / cue / log files.
            username: Optional raw Soulseek peer username (fallback when not using candidate_id).
            files: Optional raw list of {"filename": str, "size": int} dicts (fallback).
        """
        return await svc.download_candidate(
            candidate_id=candidate_id,
            include_extras=include_extras,
            username=username,
            files=files,
        )

    @mcp.tool()
    async def batch_search_playlist(
        queries: list[str],
        mode: Literal["track", "album"] = "track",
        format_filter: str = "any",
        min_bitrate: int | None = None,
        wait_seconds: float = 8.0,
        auto_enqueue: bool = False,
        include_extras: bool = True,
    ) -> dict[str, Any]:
        """Search a list of tracks or albums and produce a matched preview plan or enqueue directly.

        Args:
            queries: List of up to 50 search strings (e.g. ["Artist - Song 1", "Artist - Song 2"]).
            mode: "track" (default for playlists) or "album".
            format_filter: Format filter applied to all queries ("any", "flac", "mp3_320", etc.).
            min_bitrate: Optional minimum bitrate in kbps.
            wait_seconds: Search wait time per item (default 8s).
            auto_enqueue: Default False returns a preview table + batch_id for confirmation;
                set True only when the user asks to download everything immediately.
            include_extras: Include cover/cue/log files when mode="album".
        """
        return await svc.batch_search_playlist(
            queries,
            mode=mode,
            format_filter=format_filter,
            min_bitrate=min_bitrate,
            wait_seconds=wait_seconds,
            auto_enqueue=auto_enqueue,
            include_extras=include_extras,
        )

    @mcp.tool()
    async def enqueue_batch(
        batch_id: str,
        indices: list[int] | None = None,
        use_backup: list[int] | None = None,
        include_extras: bool = True,
    ) -> dict[str, Any]:
        """Enqueue matched candidates from a previous batch_search_playlist preview.

        Args:
            batch_id: Batch ID returned by batch_search_playlist (e.g. "b1").
            indices: Optional 1-based item indices to enqueue (omit to enqueue all matched items).
            use_backup: Optional 1-based indices where #2 backup source overrides #1 primary.
            include_extras: Include cover/cue/log files for album candidates.
        """
        return await svc.enqueue_batch(
            batch_id,
            indices=indices,
            use_backup=use_backup,
            include_extras=include_extras,
        )

    @mcp.tool()
    async def get_downloads(
        state_filter: Literal["all", "active", "queued", "failed", "completed"] = "all",
        limit: int = 50,
    ) -> dict[str, Any]:
        """Inspect current slskd download progress, queued items, and failed/stuck transfers.

        Args:
            state_filter: Filter by "all", "active", "queued", "failed", or "completed".
            limit: Max transfer items returned (default 50).
        """
        return await svc.get_downloads(state_filter=state_filter, limit=limit)

    @mcp.tool()
    async def manage_download(
        username: str,
        transfer_id: str,
        remove: bool = True,
        find_alternative: bool = False,
        retry_query: str | None = None,
        mode: Literal["track", "album"] = "track",
        format_filter: str = "any",
        auto_enqueue_alternative: bool = False,
    ) -> dict[str, Any]:
        """Cancel/remove a stuck or failed download and optionally search for an alternative peer.

        Args:
            username: Peer username from get_downloads.
            transfer_id: Transfer ID from get_downloads.
            remove: Whether to also remove the entry from slskd's queue (default True).
            find_alternative: If True, re-search Soulseek excluding this failed peer.
            retry_query: Optional query override for re-sourcing (inferred from path if omitted).
            mode: "track" or "album" when re-searching.
            format_filter: Format filter when re-searching.
            auto_enqueue_alternative: If True, immediately enqueue the top alternative candidate.
        """
        return await svc.manage_download(
            username,
            transfer_id,
            remove=remove,
            find_alternative=find_alternative,
            retry_query=retry_query,
            mode=mode,
            format_filter=format_filter,
            auto_enqueue_alternative=auto_enqueue_alternative,
        )

    return mcp


def main() -> None:
    """Entry point for stdio MCP execution."""
    server = create_mcp_server()
    server.run(transport="stdio")


if __name__ == "__main__":
    main()
