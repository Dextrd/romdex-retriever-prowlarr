"""Prowlarr's HTTP API, as far as this plugin uses it. qBittorrent's is romdex-retriever-qbit-kit's."""

from __future__ import annotations

from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx

USER_AGENT = "Romdex-retriever-prowlarr/1 (+https://github.com/Dextrd/romdex-retriever-prowlarr)"
# Console, with its own categories under it.
CONSOLE_CATEGORY = 1000


def http(base_url: str, headers: dict[str, str]) -> httpx.Client:
    """The HTTP client every call goes through; tests swap in a fake one."""
    return httpx.Client(base_url=base_url, headers={"User-Agent": USER_AGENT, **headers}, timeout=30)


class Prowlarr:
    def __init__(self, settings: dict[str, Any]):
        self.url = str(settings.get("prowlarrUrl") or "").rstrip("/")
        self.key = str(settings.get("prowlarrApiKey") or "")
        self.client = http(self.url, {"X-Api-Key": self.key})

    def __enter__(self) -> Prowlarr:
        return self

    def __exit__(self, *_: Any) -> None:
        self.client.close()

    def status(self) -> dict[str, Any]:
        return self._get("/api/v1/system/status")

    def indexers(self) -> list[dict[str, Any]]:
        return [i for i in self._get("/api/v1/indexer") if i.get("enable")]

    def search(self, query: str) -> list[dict[str, Any]]:
        params = {"query": query, "type": "search", "categories": CONSOLE_CATEGORY, "limit": 100}
        response = self.client.get("/api/v1/search", params=params, timeout=90)
        response.raise_for_status()
        return [r for r in response.json() if r.get("protocol") == "torrent"]

    def torrent(self, link: str) -> bytes | str:
        """The .torrent file behind a release's download link, or the magnet link it redirects to."""
        response = self.client.get(with_key(link, self.key))
        if response.is_redirect and (location := response.headers.get("location", "")).startswith("magnet:"):
            return location
        response.raise_for_status()
        return response.content

    def _get(self, path: str) -> Any:
        response = self.client.get(path)
        if response.status_code == 401:
            raise PermissionError("Prowlarr refused the API key.")
        response.raise_for_status()
        return response.json()


def without_key(link: str) -> str:
    """Prowlarr puts its API key in download links; it's left out of what Romdex stores and added back to fetch."""
    parts = urlparse(link)
    return urlunparse(parts._replace(query=urlencode([(k, v) for k, v in parse_qsl(parts.query) if k != "apikey"])))


def with_key(link: str, key: str) -> str:
    parts = urlparse(link)
    query = [(k, v) for k, v in parse_qsl(parts.query) if k != "apikey"]
    return urlunparse(parts._replace(query=urlencode([("apikey", key), *query]))) if key else link
