"""The Prowlarr and qBittorrent retrieval plugin's HTTP API (Romdex retrieval contract v1.0)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import romdex_retriever_qbit as qbit
from romdex_retriever import Candidate, FetchRequest, Retriever, SearchRequest, Work, error

from . import retrieve
from .clients import Prowlarr

VERSION = "0.1.0"

SETTINGS_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "prowlarrUrl": {"type": "string", "default": "http://prowlarr:9696", "title": "Prowlarr address"},
        "prowlarrApiKey": {"type": "string", "title": "Prowlarr API key", "writeOnly": True,
                           "description": "In Prowlarr under Settings → General."},
        **{name: qbit.SETTINGS[name] for name in ("qbittorrentUrl", "qbittorrentUsername", "qbittorrentPassword",
                                                   "category", "savePath", "downloadsFolder")},
        "minSeeders": {"type": "integer", "minimum": 0, "default": 1, "title": "Fewest seeders",
                       "description": "Torrents with fewer seeders aren't offered."},
        "minScore": {"type": "number", "minimum": 0, "maximum": 1, "default": 0.6, "title": "Lowest match score",
                     "description": "Torrents that match the game less well than this aren't offered. A file named "
                                    "as the DAT names a dump always is."},
        "afterwards": qbit.SETTINGS["afterwards"],
        "reflinks": qbit.SETTINGS["reflinks"],
    },
}

retriever = Retriever({
    "id": "romdex.retrieval.prowlarr",
    "name": "Prowlarr",
    "version": VERSION,
    "contractVersion": "1.0",
    "description": "Searches the torrent indexers you've set up in Prowlarr and downloads with your qBittorrent, "
                   "taking only the files of the dump asked for.",
    "homepage": "https://github.com/Dextrd/romdex-retriever-prowlarr",
    "settingsSchema": SETTINGS_SCHEMA,
    "access": {"network": ["your Prowlarr", "your qBittorrent"], "files": ["staging (write)", "qBittorrent's downloads (read)"]},
})
qbit.add_reflink_check(retriever)
app = retriever.app


@retriever.validate_settings
def check_settings(settings: dict[str, Any]) -> None:
    # Not marked required in the schema: Romdex adds a plugin before its settings can be filled in, and health says
    # what's missing until they are.
    for name in ("prowlarrUrl", "prowlarrApiKey"):
        if not settings.get(name):
            raise error(400, f"{SETTINGS_SCHEMA['properties'][name]['title']} is needed.", "invalid-settings")
    qbit.validate(settings)


@retriever.on_health
def health(settings: dict[str, Any]) -> dict[str, Any]:
    try:
        with Prowlarr(settings) as prowlarr:
            version, indexers = prowlarr.status().get("version"), len(prowlarr.indexers())
    except Exception as e:
        return {"status": "unhealthy", "message": f"Couldn't reach Prowlarr: {e}"}
    try:
        found = qbit.status(settings)
    except Exception as e:
        return {"status": "unhealthy", "message": f"Couldn't reach qBittorrent: {e}"}
    qbit.tidy(settings, retriever.jobs.running())
    message = f"Prowlarr {version} with {indexers} indexer{'s' if indexers != 1 else ''}, qBittorrent {found.version}"
    if found.problems:
        return {"status": "degraded", "message": f"{message}, but {'; and '.join(found.problems)}."}
    if indexers == 0:
        return {"status": "degraded", "message": f"{message}; add indexers in Prowlarr to find anything."}
    return {"status": "healthy", "message": message}


@retriever.on_search
def search(request: SearchRequest) -> list[Candidate]:
    try:
        return retrieve.search(request.target, max(1, min(request.limit, 25)), request.settings)
    except PermissionError as e:
        raise error(502, str(e), "source-unavailable")
    except Exception as e:
        raise error(502, f"Prowlarr search failed: {e}", "source-unavailable")


@retriever.on_fetch
def fetch(request: FetchRequest, directory: Path) -> Work:
    # Clears up marks a restart left on qBittorrent's torrents, once after starting.
    qbit.tidy(request.settings, retriever.jobs.running() | {request.job_id})
    return lambda job: retrieve.fetch(job, request.candidate.candidate_id, request.target, directory, request.settings)
