"""Async REST API client for slskd (v0)."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any
from urllib.parse import quote

import httpx

from soulseek_mcp.config import Settings


class SlskdError(Exception):
    """Base error for slskd operations."""


class SlskdConnectionError(SlskdError):
    """Raised when slskd HTTP endpoint cannot be reached."""


class SlskdAuthError(SlskdError):
    """Raised when slskd rejects authentication."""


class SlskdApiError(SlskdError):
    """Raised when slskd returns an unexpected non-2xx HTTP status."""

    def __init__(self, status_code: int, message: str) -> None:
        super().__init__(f"slskd API error ({status_code}): {message}")
        self.status_code = status_code
        self.detail = message


@dataclass(slots=True)
class TransferItem:
    """Normalized view of a single slskd download transfer."""

    username: str
    directory: str
    transfer_id: str
    filename: str
    size: int
    bytes_transferred: int
    percent_complete: float
    average_speed: float
    state: str
    status_bucket: str
    exception: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "username": self.username,
            "directory": self.directory,
            "transfer_id": self.transfer_id,
            "filename": self.filename,
            "size_mb": round(self.size / (1024 * 1024), 2) if self.size else 0.0,
            "percent_complete": round(self.percent_complete, 1),
            "speed_kbps": round(self.average_speed / 1024, 1) if self.average_speed else 0.0,
            "state": self.state,
            "bucket": self.status_bucket,
            "exception": self.exception,
        }


def classify_transfer_state(state: str) -> str:
    """Map slskd transfer state strings into simple buckets."""
    lower = (state or "").lower()
    if "succeeded" in lower:
        return "completed"
    if any(
        token in lower
        for token in (
            "errored",
            "rejected",
            "timedout",
            "timed out",
            "cancelled",
            "canceled",
            "aborted",
            "failed",
        )
    ):
        return "failed"
    if any(token in lower for token in ("inprogress", "in progress", "initializing", "requested")):
        return "active"
    if "queued" in lower or "remotely" in lower or "locally" in lower:
        return "queued"
    if "completed" in lower:
        return "completed"
    return "queued"


def flatten_downloads(raw_downloads: list[dict[str, Any]]) -> list[TransferItem]:
    """Flatten slskd's nested user -> directories -> files download response."""
    items: list[TransferItem] = []
    for user_entry in raw_downloads or []:
        username = str(user_entry.get("username", ""))
        for dir_entry in user_entry.get("directories") or []:
            directory = str(dir_entry.get("directory", ""))
            for file_entry in dir_entry.get("files") or []:
                state = str(file_entry.get("state", "Unknown"))
                items.append(
                    TransferItem(
                        username=username,
                        directory=directory,
                        transfer_id=str(file_entry.get("id", "")),
                        filename=str(file_entry.get("filename", "")),
                        size=int(file_entry.get("size") or 0),
                        bytes_transferred=int(file_entry.get("bytesTransferred") or 0),
                        percent_complete=float(file_entry.get("percentComplete") or 0.0),
                        average_speed=float(file_entry.get("averageSpeed") or 0.0),
                        state=state,
                        status_bucket=classify_transfer_state(state),
                        exception=file_entry.get("exception"),
                    )
                )
    return items


class SlskdClient:
    """Thin asynchronous client for slskd's /api/v0 REST interface."""

    def __init__(self, settings: Settings, http_client: httpx.AsyncClient | None = None) -> None:
        self._settings = settings
        self._external_client = http_client

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self._settings.slskd_api_key:
            headers["X-API-Key"] = self._settings.slskd_api_key
        return headers

    async def _request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        timeout: float | None = None,
    ) -> Any:
        url = f"{self._settings.slskd_url}{path}"
        headers = self._headers()
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        effective_timeout = timeout if timeout is not None else self._settings.slskd_http_timeout
        last_exc: httpx.RequestError | None = None
        max_attempts = 2 if method in ("GET", "DELETE") else 1
        response: httpx.Response | None = None

        for attempt in range(max_attempts):
            try:
                if self._external_client is not None:
                    response = await self._external_client.request(
                        method, url, params=params, json=json_body, headers=headers
                    )
                else:
                    async with httpx.AsyncClient(timeout=effective_timeout) as client:
                        response = await client.request(
                            method, url, params=params, json=json_body, headers=headers
                        )
                break
            except httpx.RemoteProtocolError as exc:
                last_exc = exc
                if attempt + 1 < max_attempts:
                    continue
                detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                raise SlskdConnectionError(
                    f"Cannot connect to slskd at {self._settings.slskd_url}: {detail}"
                ) from exc
            except httpx.RequestError as exc:
                detail = f"{type(exc).__name__}: {exc}" if str(exc) else type(exc).__name__
                raise SlskdConnectionError(
                    f"Cannot connect to slskd at {self._settings.slskd_url}: {detail}"
                ) from exc

        if response is None:  # pragma: no cover - defensive guard
            detail = type(last_exc).__name__ if last_exc else "Unknown request error"
            raise SlskdConnectionError(
                f"Cannot connect to slskd at {self._settings.slskd_url}: {detail}"
            )

        if response.status_code in (401, 403):
            raise SlskdAuthError(
                f"Authentication failed against slskd ({response.status_code}). "
                "Check SLSKD_API_KEY and slskd.yml api_keys configuration."
            )
        if response.status_code >= 400:
            detail = response.text.strip() or response.reason_phrase
            raise SlskdApiError(response.status_code, detail)

        if response.status_code == 204 or not response.content:
            return None

        content_type = response.headers.get("content-type", "")
        if "application/json" in content_type:
            return response.json()
        return response.text

    # --- Application & Server ---

    async def get_application(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/v0/application")
        return data if isinstance(data, dict) else {}

    async def stop_application(self) -> None:
        await self._request("DELETE", "/api/v0/application")

    async def get_server_state(self) -> dict[str, Any]:
        data = await self._request("GET", "/api/v0/server")
        return data if isinstance(data, dict) else {}

    async def connect_server(self) -> None:
        await self._request("PUT", "/api/v0/server")

    # --- Searches ---

    async def start_search(
        self,
        search_text: str,
        *,
        search_timeout_ms: int = 12000,
        filter_responses: bool = True,
        response_limit: int = 100,
        file_limit: int = 10000,
    ) -> dict[str, Any]:
        payload = {
            "searchText": search_text,
            "searchTimeout": search_timeout_ms,
            "filterResponses": filter_responses,
            "responseLimit": response_limit,
            "fileLimit": file_limit,
        }
        data = await self._request("POST", "/api/v0/searches", json_body=payload)
        return data if isinstance(data, dict) else {}

    async def get_search(
        self, search_id: str, *, include_responses: bool = False
    ) -> dict[str, Any]:
        encoded_id = quote(search_id, safe="")
        data = await self._request(
            "GET",
            f"/api/v0/searches/{encoded_id}",
            params={"includeResponses": str(include_responses).lower()},
        )
        return data if isinstance(data, dict) else {}

    async def get_search_responses(self, search_id: str) -> list[dict[str, Any]]:
        encoded_id = quote(search_id, safe="")
        data = await self._request("GET", f"/api/v0/searches/{encoded_id}/responses")
        return data if isinstance(data, list) else []

    async def stop_search(self, search_id: str) -> None:
        encoded_id = quote(search_id, safe="")
        await self._request("PUT", f"/api/v0/searches/{encoded_id}")

    async def delete_search(self, search_id: str) -> None:
        encoded_id = quote(search_id, safe="")
        await self._request("DELETE", f"/api/v0/searches/{encoded_id}")

    # --- Downloads ---

    async def get_downloads(self, *, include_removed: bool = False) -> list[dict[str, Any]]:
        data = await self._request(
            "GET",
            "/api/v0/transfers/downloads",
            params={"includeRemoved": str(include_removed).lower()},
        )
        return data if isinstance(data, list) else []

    async def enqueue_download(
        self, username: str, files: list[dict[str, Any]]
    ) -> dict[str, Any] | list[Any] | None:
        encoded_user = quote(username, safe="")
        payload = [{"filename": f["filename"], "size": int(f.get("size", 0))} for f in files]
        return await self._request(
            "POST", f"/api/v0/transfers/downloads/{encoded_user}", json_body=payload
        )

    async def cancel_download(
        self, username: str, transfer_id: str, *, remove: bool = False
    ) -> None:
        encoded_user = quote(username, safe="")
        encoded_id = quote(transfer_id, safe="")
        await self._request(
            "DELETE",
            f"/api/v0/transfers/downloads/{encoded_user}/{encoded_id}",
            params={"remove": str(remove).lower()},
        )

    async def remove_completed_downloads(self) -> None:
        await self._request("DELETE", "/api/v0/transfers/downloads/all/completed")

    # --- Users / Browse ---

    async def browse_user(
        self, username: str, *, timeout: float | None = None
    ) -> dict[str, Any]:
        encoded_user = quote(username, safe="")
        browse_timeout = (
            timeout if timeout is not None else max(self._settings.slskd_http_timeout, 45.0)
        )
        data = await self._request(
            "GET",
            f"/api/v0/users/{encoded_user}/browse",
            timeout=browse_timeout,
        )
        return data if isinstance(data, dict) else {}
