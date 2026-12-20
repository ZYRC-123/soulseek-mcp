"""Pure search clustering, availability-first ranking, and short-ID candidate caching."""

from __future__ import annotations

import math
import re
from collections import Counter, OrderedDict
from dataclasses import dataclass, field
from typing import Any

AUDIO_EXTENSIONS: frozenset[str] = frozenset(
    {
        "flac",
        "wav",
        "aiff",
        "aif",
        "alac",
        "ape",
        "wv",
        "dsf",
        "dff",
        "mp3",
        "m4a",
        "aac",
        "ogg",
        "opus",
        "wma",
    }
)

LOSSLESS_EXTENSIONS: frozenset[str] = frozenset(
    {"flac", "wav", "aiff", "aif", "alac", "ape", "wv", "dsf", "dff"}
)

LOSSY_EXTENSIONS: frozenset[str] = AUDIO_EXTENSIONS - LOSSLESS_EXTENSIONS

EXTRA_EXTENSIONS: frozenset[str] = frozenset(
    {"jpg", "jpeg", "png", "webp", "cue", "log", "txt", "nfo", "m3u", "m3u8", "pdf"}
)

_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)


def split_remote_path(path: str) -> tuple[str, str]:
    """Split a Soulseek remote path (Windows \\ or Unix /) into (parent_dir, basename)."""
    last_sep = max(path.rfind("\\"), path.rfind("/"))
    if last_sep == -1:
        return "", path
    return path[:last_sep], path[last_sep + 1 :]


def get_extension(filename: str) -> str:
    """Return lowercase extension without leading dot, or empty string."""
    _, base = split_remote_path(filename)
    dot = base.rfind(".")
    if dot <= 0 or dot == len(base) - 1:
        return ""
    return base[dot + 1 :].lower()


def tokenize(text: str) -> list[str]:
    """Extract lowercase alphanumeric/unicode search tokens."""
    return [tok.lower() for tok in _TOKEN_RE.findall(text) if len(tok) >= 2 or tok.isdigit()]


def parse_format_filter(format_filter: str | None) -> tuple[str, set[str]]:
    """Parse user format_filter into (kind, allowed_extensions)."""
    if not format_filter:
        return "any", set()
    normalized = format_filter.strip().lower()
    if normalized in ("", "any", "all"):
        return "any", set()
    if normalized == "lossless":
        return "lossless", set(LOSSLESS_EXTENSIONS)
    if normalized == "lossy":
        return "lossy", set(LOSSY_EXTENSIONS)
    if normalized in ("mp3_320", "320", "mp3-320"):
        return "mp3_320", {"mp3"}
    exts = {part.strip().lstrip(".") for part in normalized.split(",") if part.strip()}
    return "custom", exts


def format_duration(length_seconds: int | None) -> str | None:
    """Format duration in seconds as m:ss (or h:mm:ss for 1h+ tracks)."""
    if not length_seconds or length_seconds <= 0:
        return None
    hours, rem = divmod(length_seconds, 3600)
    mins, secs = divmod(rem, 60)
    if hours:
        return f"{hours}:{mins:02d}:{secs:02d}"
    return f"{mins}:{secs:02d}"


def normalize_remote_path(path: str) -> str:
    """Normalize a remote Soulseek path for separator- and case-insensitive comparison."""
    return path.replace("\\", "/").strip("/").lower()


@dataclass(slots=True)
class RemoteFile:
    """Parsed metadata for a single file returned by a Soulseek peer."""

    filename: str
    size: int
    extension: str
    is_audio: bool
    is_extra: bool
    bitrate: int | None = None
    bit_depth: int | None = None
    sample_rate: int | None = None
    length_seconds: int | None = None

    def to_enqueue_dict(self) -> dict[str, Any]:
        return {"filename": self.filename, "size": self.size}

    def to_detail_dict(self, index: int) -> dict[str, Any]:
        _, basename = split_remote_path(self.filename)
        return {
            "index": index,
            "filename": self.filename,
            "basename": basename,
            "kind": "audio" if self.is_audio else "extra",
            "extension": self.extension,
            "size": self.size,
            "size_mb": round(self.size / (1024 * 1024), 2),
            "duration": format_duration(self.length_seconds),
            "duration_seconds": self.length_seconds,
            "bitrate": self.bitrate,
            "bit_depth": self.bit_depth,
            "sample_rate": self.sample_rate,
        }


@dataclass(slots=True)
class RankedCandidate:
    """A ranked album folder or single track candidate ready for LLM review & download."""

    candidate_id: str
    mode: str
    username: str
    directory: str
    title: str
    score: float
    has_free_upload_slot: bool
    queue_length: int
    upload_speed_bps: int
    audio_files: list[RemoteFile] = field(default_factory=list)
    extra_files: list[RemoteFile] = field(default_factory=list)
    format_summary: str = ""
    total_size_bytes: int = 0

    def to_summary_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "candidate_id": self.candidate_id,
            "mode": self.mode,
            "username": self.username,
            "title": self.title,
            "directory": self.directory,
            "format": self.format_summary,
            "track_count": len(self.audio_files),
            "extras_count": len(self.extra_files),
            "total_size_mb": round(self.total_size_bytes / (1024 * 1024), 2),
            "free_slot": self.has_free_upload_slot,
            "queue_length": self.queue_length,
            "upload_speed_kbps": round(self.upload_speed_bps / 1024, 1),
            "score": round(self.score, 1),
        }
        if self.mode == "album":
            sample_names = [split_remote_path(f.filename)[1] for f in self.audio_files[:5]]
            payload["sample_tracks"] = sample_names
            if len(self.audio_files) > 5:
                payload["has_more_tracks"] = True
        else:
            f = self.audio_files[0]
            payload["filename"] = split_remote_path(f.filename)[1]
            duration = format_duration(f.length_seconds)
            if duration:
                payload["duration"] = duration
        return payload

    def ordered_files(self, *, include_extras: bool = True) -> list[RemoteFile]:
        selected = list(self.audio_files)
        if include_extras and self.mode == "album":
            selected.extend(self.extra_files)
        return selected

    def indexed_files(self, *, include_extras: bool = True) -> list[dict[str, Any]]:
        return [
            rf.to_detail_dict(idx)
            for idx, rf in enumerate(self.ordered_files(include_extras=include_extras), start=1)
        ]

    def select_files(
        self,
        *,
        include_extras: bool = True,
        indices: list[int] | None = None,
        filenames: list[str] | None = None,
    ) -> tuple[list[RemoteFile], list[int], list[str]]:
        """Select all files or a subset by 1-based indices and/or filenames/basenames."""
        pool = self.ordered_files(include_extras=include_extras)
        if indices is None and filenames is None:
            return pool, [], []

        selected_positions: set[int] = set()
        unmatched_indices: list[int] = []
        unmatched_filenames: list[str] = []

        for idx in indices or []:
            if isinstance(idx, int) and 1 <= idx <= len(pool):
                selected_positions.add(idx - 1)
            else:
                unmatched_indices.append(idx)

        if filenames:
            by_exact_full: dict[str, list[int]] = {}
            by_exact_base: dict[str, list[int]] = {}
            by_norm_full: dict[str, list[int]] = {}
            by_norm_base: dict[str, list[int]] = {}
            for pos, rf in enumerate(pool):
                _, base = split_remote_path(rf.filename)
                by_exact_full.setdefault(rf.filename, []).append(pos)
                by_exact_base.setdefault(base, []).append(pos)
                by_norm_full.setdefault(normalize_remote_path(rf.filename), []).append(pos)
                by_norm_base.setdefault(base.lower(), []).append(pos)

            for raw_name in filenames:
                needle = raw_name.strip()
                if not needle:
                    continue
                norm_needle = normalize_remote_path(needle)
                _, needle_base = split_remote_path(needle)
                matched = (
                    by_exact_full.get(needle)
                    or by_exact_base.get(needle)
                    or by_norm_full.get(norm_needle)
                    or by_norm_base.get(needle_base.lower())
                )
                if matched:
                    selected_positions.update(matched)
                else:
                    unmatched_filenames.append(raw_name)

        selected = [pool[pos] for pos in sorted(selected_positions)]
        return selected, unmatched_indices, unmatched_filenames

    def files_for_download(self, *, include_extras: bool = True) -> list[dict[str, Any]]:
        return [f.to_enqueue_dict() for f in self.ordered_files(include_extras=include_extras)]


def _matches_format(
    rf: RemoteFile, filter_kind: str, allowed_exts: set[str], min_bitrate: int | None
) -> bool:
    if not rf.is_audio:
        return False
    if filter_kind == "mp3_320":
        if rf.extension != "mp3":
            return False
        if rf.bitrate is not None and rf.bitrate < 310:
            return False
        if rf.bitrate is None and "320" not in rf.filename.lower():
            return False
    elif filter_kind != "any" and rf.extension not in allowed_exts:
        return False

    return not (min_bitrate is not None and rf.bitrate is not None and rf.bitrate < min_bitrate)


def _summarize_formats(files: list[RemoteFile]) -> str:
    if not files:
        return "unknown"
    ext_counts = Counter(f.extension.upper() for f in files)
    dominant_ext, _ = ext_counts.most_common(1)[0]
    parts = [dominant_ext]

    bit_depths = [f.bit_depth for f in files if f.bit_depth]
    sample_rates = [f.sample_rate for f in files if f.sample_rate]
    bitrates = [f.bitrate for f in files if f.bitrate]

    if bit_depths and sample_rates:
        depth = Counter(bit_depths).most_common(1)[0][0]
        rate = Counter(sample_rates).most_common(1)[0][0]
        rate_khz = f"{rate / 1000:g}kHz"
        parts.append(f"{depth}-bit/{rate_khz}")
    elif bitrates:
        br = Counter(bitrates).most_common(1)[0][0]
        parts.append(f"{br}kbps")

    if len(ext_counts) > 1:
        parts.append(f"(+{len(ext_counts) - 1} other fmt)")
    return " ".join(parts)


def _compute_score(
    *,
    has_free_slot: bool,
    queue_length: int,
    upload_speed_bps: int,
    query_tokens: list[str],
    haystack_text: str,
    mode: str,
    track_count: int,
) -> float:
    """Availability + completeness scoring with NO fixed audio-format bias."""
    score = 0.0

    # 1. Availability (dominant factor: free slot + short queue + upload speed)
    if has_free_slot:
        score += 35.0
    safe_queue = max(0, queue_length)
    score += 25.0 / (1.0 + safe_queue / 5.0)

    speed_kbps = max(0.0, upload_speed_bps / 1024.0)
    score += min(20.0, math.log1p(speed_kbps) * 3.0)

    # 2. Relevance to user query tokens
    if query_tokens:
        hay_lower = haystack_text.lower()
        matched = sum(1 for tok in query_tokens if tok in hay_lower)
        score += 25.0 * (matched / len(query_tokens))

    # 3. Completeness heuristic for album folders
    if mode == "album":
        if 4 <= track_count <= 30:
            score += 15.0
        elif 2 <= track_count <= 3 or 31 <= track_count <= 60:
            score += 8.0
        elif track_count == 1:
            score += 2.0
        elif track_count > 80:
            # Penalize unsorted mega-folders ("My Music/")
            score -= 8.0

    return score


def _parse_remote_file(raw: dict[str, Any]) -> RemoteFile | None:
    if raw.get("isLocked"):
        return None
    filename = str(raw.get("filename") or "")
    size = int(raw.get("size") or 0)
    if not filename or size <= 0:
        return None
    ext = get_extension(filename)
    return RemoteFile(
        filename=filename,
        size=size,
        extension=ext,
        is_audio=ext in AUDIO_EXTENSIONS,
        is_extra=ext in EXTRA_EXTENSIONS,
        bitrate=int(raw["bitRate"]) if raw.get("bitRate") else None,
        bit_depth=int(raw["bitDepth"]) if raw.get("bitDepth") else None,
        sample_rate=int(raw["sampleRate"]) if raw.get("sampleRate") else None,
        length_seconds=int(raw["length"]) if raw.get("length") else None,
    )


def rank_search_responses(
    responses: list[dict[str, Any]],
    *,
    query: str,
    mode: str = "album",
    format_filter: str | None = "any",
    min_bitrate: int | None = None,
    exclude_users: set[str] | None = None,
    limit: int = 8,
    max_per_user: int | None = None,
    search_prefix: str = "s1",
) -> list[RankedCandidate]:
    """Filter, cluster, and rank raw slskd search responses into compact candidates."""
    mode_norm = "track" if mode.strip().lower() == "track" else "album"
    filter_kind, allowed_exts = parse_format_filter(format_filter)
    excluded = {u.lower() for u in (exclude_users or set())}
    query_tokens = tokenize(query)

    candidates: list[RankedCandidate] = []

    for resp in responses or []:
        username = str(resp.get("username") or "")
        if not username or username.lower() in excluded:
            continue

        has_free_slot = bool(resp.get("hasFreeUploadSlot"))
        queue_length = int(resp.get("queueLength") or 0)
        upload_speed = int(resp.get("uploadSpeed") or 0)
        raw_files = resp.get("files") or []

        parsed_files = [rf for raw in raw_files if (rf := _parse_remote_file(raw)) is not None]
        if not parsed_files:
            continue

        if mode_norm == "track":
            for rf in parsed_files:
                if not _matches_format(rf, filter_kind, allowed_exts, min_bitrate):
                    continue
                parent_dir, basename = split_remote_path(rf.filename)
                score = _compute_score(
                    has_free_slot=has_free_slot,
                    queue_length=queue_length,
                    upload_speed_bps=upload_speed,
                    query_tokens=query_tokens,
                    haystack_text=rf.filename,
                    mode="track",
                    track_count=1,
                )
                candidates.append(
                    RankedCandidate(
                        candidate_id="",
                        mode="track",
                        username=username,
                        directory=parent_dir,
                        title=basename,
                        score=score,
                        has_free_upload_slot=has_free_slot,
                        queue_length=queue_length,
                        upload_speed_bps=upload_speed,
                        audio_files=[rf],
                        extra_files=[],
                        format_summary=_summarize_formats([rf]),
                        total_size_bytes=rf.size,
                    )
                )
        else:
            # Group by parent directory within this peer's response
            grouped: dict[str, tuple[list[RemoteFile], list[RemoteFile]]] = {}
            for rf in parsed_files:
                parent_dir, _ = split_remote_path(rf.filename)
                bucket = grouped.setdefault(parent_dir, ([], []))
                if rf.is_audio:
                    bucket[0].append(rf)
                elif rf.is_extra:
                    bucket[1].append(rf)

            for parent_dir, (audio_list, extra_list) in grouped.items():
                matching_audio = [
                    rf
                    for rf in audio_list
                    if _matches_format(rf, filter_kind, allowed_exts, min_bitrate)
                ]
                if not matching_audio:
                    continue

                matching_audio.sort(key=lambda x: x.filename.lower())
                extra_list.sort(key=lambda x: x.filename.lower())
                _, folder_name = split_remote_path(parent_dir)
                haystack = f"{parent_dir} " + " ".join(
                    split_remote_path(f.filename)[1] for f in matching_audio[:10]
                )
                score = _compute_score(
                    has_free_slot=has_free_slot,
                    queue_length=queue_length,
                    upload_speed_bps=upload_speed,
                    query_tokens=query_tokens,
                    haystack_text=haystack,
                    mode="album",
                    track_count=len(matching_audio),
                )
                total_size = sum(f.size for f in matching_audio) + sum(f.size for f in extra_list)
                candidates.append(
                    RankedCandidate(
                        candidate_id="",
                        mode="album",
                        username=username,
                        directory=parent_dir,
                        title=folder_name or parent_dir or username,
                        score=score,
                        has_free_upload_slot=has_free_slot,
                        queue_length=queue_length,
                        upload_speed_bps=upload_speed,
                        audio_files=matching_audio,
                        extra_files=extra_list,
                        format_summary=_summarize_formats(matching_audio),
                        total_size_bytes=total_size,
                    )
                )

    candidates.sort(
        key=lambda c: (c.score, c.has_free_upload_slot, -c.queue_length, c.upload_speed_bps),
        reverse=True,
    )

    cap = max(1, limit)
    if max_per_user is not None and max_per_user > 0:
        selected: list[RankedCandidate] = []
        overflow: list[RankedCandidate] = []
        per_user_counts: dict[str, int] = {}
        for cand in candidates:
            user_key = cand.username.lower()
            if per_user_counts.get(user_key, 0) < max_per_user:
                selected.append(cand)
                per_user_counts[user_key] = per_user_counts.get(user_key, 0) + 1
                if len(selected) >= cap:
                    break
            else:
                overflow.append(cand)
        if len(selected) < cap:
            selected.extend(overflow[: cap - len(selected)])
        top = selected[:cap]
    else:
        top = candidates[:cap]

    for idx, cand in enumerate(top, start=1):
        cand.candidate_id = f"{search_prefix}-c{idx}"
    return top


@dataclass(slots=True)
class BatchMatchEntry:
    """One row in a batch playlist preview."""

    index: int
    query: str
    primary: RankedCandidate | None
    backup: RankedCandidate | None

    def to_preview_dict(self) -> dict[str, Any]:
        return {
            "index": self.index,
            "query": self.query,
            "matched": self.primary is not None,
            "primary": self.primary.to_summary_dict() if self.primary else None,
            "backup": self.backup.to_summary_dict() if self.backup else None,
        }


class CandidateStore:
    """Bounded in-memory store for recent search candidates and batch previews."""

    def __init__(self, *, max_candidates: int = 400, max_batches: int = 20) -> None:
        self._max_candidates = max_candidates
        self._max_batches = max_batches
        self._search_counter = 0
        self._batch_counter = 0
        self._candidates: OrderedDict[str, RankedCandidate] = OrderedDict()
        self._batches: OrderedDict[str, list[BatchMatchEntry]] = OrderedDict()

    def next_search_prefix(self) -> str:
        self._search_counter += 1
        return f"s{self._search_counter}"

    def save_candidates(self, candidates: list[RankedCandidate]) -> None:
        for cand in candidates:
            self._candidates[cand.candidate_id] = cand
            self._candidates.move_to_end(cand.candidate_id)
        while len(self._candidates) > self._max_candidates:
            self._candidates.popitem(last=False)

    def get_candidate(self, candidate_id: str) -> RankedCandidate | None:
        return self._candidates.get(candidate_id)

    def save_batch(self, entries: list[BatchMatchEntry]) -> str:
        self._batch_counter += 1
        batch_id = f"b{self._batch_counter}"
        self._batches[batch_id] = entries
        self._batches.move_to_end(batch_id)
        while len(self._batches) > self._max_batches:
            self._batches.popitem(last=False)
        for entry in entries:
            if entry.primary:
                self.save_candidates([entry.primary])
            if entry.backup:
                self.save_candidates([entry.backup])
        return batch_id

    def get_batch(self, batch_id: str) -> list[BatchMatchEntry] | None:
        return self._batches.get(batch_id)


def _join_remote_path(directory: str, filename: str) -> str:
    """Return a full Soulseek remote path, preserving filename if already path-qualified."""
    if not directory or "\\" in filename or "/" in filename:
        return filename
    sep = "/" if ("/" in directory and "\\" not in directory) else "\\"
    trimmed = directory.rstrip("/\\")
    return f"{trimmed}{sep}{filename}"


def _directory_matches_prefix(directory: str, norm_prefix: str) -> bool:
    if not norm_prefix:
        return True
    norm_dir = normalize_remote_path(directory)
    return norm_dir.startswith(norm_prefix) or norm_prefix in norm_dir


def parse_browse_response(
    raw: dict[str, Any],
    *,
    directory_prefix: str | None = None,
    limit: int = 500,
) -> dict[str, Any]:
    """Flatten, filter, and cap a slskd /api/v0/users/{username}/browse response."""
    norm_prefix = normalize_remote_path(directory_prefix or "")
    cap = max(1, min(limit, 2000))

    total_directories = 0
    matched_directories: list[str] = []
    matched_dir_set: set[str] = set()
    total_matching_files = 0
    locked_files_skipped = 0
    files_out: list[dict[str, Any]] = []

    def _walk_directory(dir_obj: dict[str, Any]) -> None:
        nonlocal total_directories, total_matching_files, locked_files_skipped
        dir_name = str(dir_obj.get("name") or dir_obj.get("fullName") or "")
        if dir_name or dir_obj.get("files"):
            total_directories += 1

        if _directory_matches_prefix(dir_name, norm_prefix):
            raw_files = dir_obj.get("files") or []
            if dir_name and dir_name not in matched_dir_set and raw_files:
                matched_dir_set.add(dir_name)
                matched_directories.append(dir_name)

            for raw_file in raw_files:
                if raw_file.get("isLocked"):
                    locked_files_skipped += 1
                    continue
                raw_name = str(
                    raw_file.get("filename")
                    or raw_file.get("fullName")
                    or raw_file.get("name")
                    or ""
                )
                size = int(raw_file.get("size") or raw_file.get("length") or 0)
                if not raw_name:
                    continue
                full_filename = _join_remote_path(dir_name, raw_name)
                parent_dir, basename = split_remote_path(full_filename)
                ext = get_extension(full_filename)
                length_val = raw_file.get("length")
                # In slskd Search/Browse File objects, `size` is bytes and `length` is seconds;
                # if `size` was missing and we fell back to `length`, don't treat bytes as seconds.
                duration_sec = (
                    int(length_val)
                    if (raw_file.get("size") is not None and length_val)
                    else None
                )

                total_matching_files += 1
                if len(files_out) < cap:
                    files_out.append(
                        {
                            "index": total_matching_files,
                            "directory": parent_dir or dir_name,
                            "filename": full_filename,
                            "basename": basename,
                            "extension": ext,
                            "size": size,
                            "size_mb": round(size / (1024 * 1024), 2),
                            "duration": format_duration(duration_sec),
                            "bitrate": (
                                int(raw_file["bitRate"]) if raw_file.get("bitRate") else None
                            ),
                            "bit_depth": int(raw_file["bitDepth"])
                            if raw_file.get("bitDepth")
                            else None,
                            "sample_rate": int(raw_file["sampleRate"])
                            if raw_file.get("sampleRate")
                            else None,
                        }
                    )

        for sub in dir_obj.get("directories") or []:
            if isinstance(sub, dict):
                _walk_directory(sub)

    for top_dir in raw.get("directories") or []:
        if isinstance(top_dir, dict):
            _walk_directory(top_dir)

    locked_dirs = raw.get("lockedDirectories") or []
    locked_dir_count = int(raw.get("lockedDirectoryCount") or len(locked_dirs))

    return {
        "directory_prefix": directory_prefix,
        "total_directories": total_directories,
        "matched_directories_count": len(matched_directories),
        "matched_directories": matched_directories[:50],
        "locked_directory_count": locked_dir_count,
        "locked_files_skipped": locked_files_skipped,
        "total_matching_files": total_matching_files,
        "returned_files": len(files_out),
        "truncated": total_matching_files > len(files_out),
        "files": files_out,
    }
