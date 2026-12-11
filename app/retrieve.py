"""Finding a game's dumps among the torrents Prowlarr's indexers offer, and fetching them with qBittorrent.

A torrent may hold one dump or a whole system's, so a dump is fetched by downloading just its files. Before offering a
torrent, its file list is read from the .torrent file, and it's offered only when it has a file named as one of the
game's dumps is in the DAT: its own files by name, such as a disc's cue sheet and tracks, or an archive or a CHD named
after the dump. Torrents that come only as a magnet link can't be checked until qBittorrent has their file list, so
they rank lower and are checked when fetched. Romdex works out what arrived by its checksums either way.
"""

from __future__ import annotations

import json
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path, PurePosixPath
from typing import Any

import romdex_retriever_qbit as qbit
from romdex_retriever import Candidate, Job, Target, TargetDump

from . import systems
from .clients import Prowlarr, without_key
from .matching import similarity, words

_CHECKED = 8  # torrents named like the game whose file lists are read per search
_SETS = 3  # and torrents named for its system, such as a whole set, which don't name the game
# What a dump may come as besides its own files, which Romdex reads inside.
CONTAINERS = {".zip", ".7z", ".chd", ".rvz"}
# Never a game: what releases bring along.
EXTRAS = {".txt", ".nfo", ".jpg", ".jpeg", ".png", ".gif", ".url", ".sfv", ".md5", ".sha1", ".dat", ".xml", ".htm",
          ".html", ".pdf", ".exe", ".torrent"}


# ---- What's in a torrent ----

def stem(path: str) -> str:
    return PurePosixPath(path).stem


def suffix(path: str) -> str:
    return PurePosixPath(path).suffix.lower()


def dumps(target: Target) -> list[TargetDump]:
    """The dumps wanted: the one asked for, or any, the preferred first."""
    return [d for d in target.dumps if not target.dump_name or d.name == target.dump_name]


def match_dump(dump: TargetDump, files: list[qbit.TorrentFile], min_score: float,
               foreign: frozenset[str] = frozenset()) -> tuple[list[qbit.TorrentFile], float] | None:
    """The dump's files in the torrent, and how sure that is: its own files by name, an archive or a CHD named after
    it, or failing those the file named most like it, but for files of other systems (`foreign`, such as .nsp)."""
    by_name: dict[str, list[qbit.TorrentFile]] = {}
    for f in files:
        by_name.setdefault(PurePosixPath(f.path).name.lower(), []).append(f)
    own = [f.name.lower() for f in dump.files]
    if own and all(n in by_name for n in own):
        picked = [by_name[n][0] for n in own]
        sizes = {f.name.lower(): f.size for f in dump.files}
        same = all(f.size == sizes[PurePosixPath(f.path).name.lower()] for f in picked)
        return picked, 1.0 if same else 0.9
    name = dump.name.lower()
    if packed := [f for f in files if stem(f.path).lower() == name and suffix(f.path) in CONTAINERS]:
        return [packed[0]], 0.95
    games = [f for f in files if suffix(f.path) not in EXTRAS and suffix(f.path) not in foreign]
    best = max(games, key=lambda f: similarity(dump.name, stem(f.path)), default=None)
    if best is None or (score := similarity(dump.name, stem(best.path)) * 0.9) < min_score:
        return None
    # A cue sheet or gdi comes with the tracks in its folder.
    if suffix(best.path) in (".cue", ".gdi"):
        folder = PurePosixPath(best.path).parent
        return [f for f in games if PurePosixPath(f.path).parent == folder], score
    return [best], score


def match(target: Target, files: list[qbit.TorrentFile], min_score: float) -> tuple[TargetDump, list[qbit.TorrentFile], float] | None:
    """The best of the game's dumps the torrent has, its files, and how sure that is; the preferred dump between
    equally good ones."""
    found = None
    foreign = _foreign(target)
    for i, dump in enumerate(dumps(target)):
        if (matched := match_dump(dump, files, min_score, foreign)) is None:
            continue
        score = matched[1] - min(i, 5) * 0.01
        if found is None or score > found[2]:
            found = (dump, matched[0], score)
    return found


# ---- Search ----

# How a release's name counts for the game, by the system it says it's for.
ON_SYSTEM, NO_SYSTEM, OTHER_SYSTEM = 1.0, 0.9, 0.5
# Words in releases' names that don't say which game it is: who dumped it, its region and the like.
_TAGS = {"rom", "roms", "romset", "nointro", "no", "intro", "redump", "tosec", "headered", "headerless", "verified",
         "set", "complete", "full", "usa", "us", "europe", "eu", "eur", "pal", "ntsc", "japan", "jp", "jpn", "jap",
         "world", "en", "multi", "rev", "proper", "repack", "cart", "cartridge"}
_YEAR = re.compile(r"(19|20)\d\d$")


def _own_name(target: Target) -> str:
    """The system's name without its maker or what's in brackets: Nintendo Entertainment System."""
    return target.system.split(" (")[0].split(" - ", 1)[-1]


def _foreign(target: Target) -> frozenset[str]:
    """Extensions of other systems' games, such as Switch's .nsp for a NES game."""
    own = systems.find(target.system)
    return frozenset(f".{e}" for s in systems.ALL if s is not own for e in s.extensions)


def system_fit(target: Target, name: str) -> tuple[float, set[str]]:
    """Whether a release's name says it's for the game's system, another, or none; and the words that said so. A name
    that has the game's system counts as on it, whatever else it names, as packs of several systems do."""
    own = systems.find(target.system)
    found, used = systems.mentions(name, ignore=words(target.title), extra=[] if own else [(_own_name(target), None)])
    if own in found:
        return ON_SYSTEM, used
    return (OTHER_SYSTEM if found else NO_SYSTEM), used


def name_fit(target: Target, name: str) -> float:
    """How alike a release's name is to the game's, from 0 to 1, leaving out the words that name a system, a region or
    who dumped it: a sequel or another game of the series has words of its own, which count against it."""
    title = words(target.title)
    tags = _TAGS | {w for d in dumps(target) for part in re.findall(r"\(([^)]*)\)", d.name) for w in words(part)
                    if not w.isdigit()}
    _, used = system_fit(target, name)
    rest = {w for w in words(name) if w in title or not (w in used or w in tags or _YEAR.match(w))}
    return len(title & rest) / len(title | rest) if title and rest else 0.0


def title_score(target: Target, name: str) -> float:
    """How well a torrent's name fits the game before its files are looked at: as the game or one of its dumps, on its
    system."""
    fit, _ = system_fit(target, name)
    return fit * max([name_fit(target, name), *(similarity(d.name, name) for d in dumps(target))])


def query(title: str) -> str:
    """What's searched for: the game's words, as indexers want every word searched for."""
    return " ".join(re.findall(r"\w+", title))


def queries(target: Target) -> list[str]:
    """The game's name; the game's name with its system's, which finds it among others' games of the same name; and
    the system's, which finds torrents of a whole set."""
    title = query(target.title)
    own = systems.find(target.system)
    found = [title, f"{title} {query(own.short)}" if own else "", query(own.name if own else _own_name(target))]
    return list(dict.fromkeys(q for q in found if q))


def search(target: Target, limit: int, settings: dict[str, Any]) -> list[Candidate]:
    min_score = float(settings.get("minScore", 0.6))
    min_seeders = int(settings.get("minSeeders", 1))
    with Prowlarr(settings) as prowlarr, ThreadPoolExecutor(max_workers=4) as pool:
        first, *more = queries(target)
        others = [pool.submit(prowlarr.search, q) for q in more]
        results = list(prowlarr.search(first))
        for other in others:
            # The game's own search has to work; the others only add to it.
            try:
                results += other.result()
            except Exception:
                pass
        releases: dict[str, dict[str, Any]] = {}
        for release in results:
            if (release.get("seeders") or 0) >= min_seeders:
                releases.setdefault(release.get("infoHash") or release.get("guid") or release["title"], release)
        ranked = sorted(releases.values(), key=lambda r: (title_score(target, r["title"]), r.get("seeders") or 0), reverse=True)
        named = ranked[:_CHECKED]
        # A set's name doesn't name the game, so those named for its system are looked in too, the best-seeded first.
        sets = sorted((r for r in ranked[_CHECKED:] if system_fit(target, r["title"])[0] == ON_SYSTEM),
                      key=lambda r: r.get("seeders") or 0, reverse=True)[:_SETS]
        checked = list(pool.map(lambda r: (r, _files(prowlarr, r)), named + sets))

    candidates = []
    for release, found in checked:
        if (candidate := _candidate(target, release, found, min_score)) and (candidate.score or 0) >= min_score:
            candidates.append(candidate)
    # Between equally good matches, the better-seeded.
    candidates.sort(key=lambda c: (c.score or 0, _seeders(c)), reverse=True)
    return candidates[:limit]


def _seeders(candidate: Candidate) -> int:
    return int(m.group(1)) if (m := re.search(r"\((\d+) seeders\)", candidate.source)) else 0


def _files(prowlarr: Prowlarr, release: dict[str, Any]) -> tuple[str, list[qbit.TorrentFile]] | str | None:
    """The release's info hash and files, its magnet link when that's all there is, or None when it can't be had."""
    link = release.get("downloadUrl")
    try:
        got = prowlarr.torrent(link) if link else release.get("magnetUrl")
        if isinstance(got, bytes):
            return qbit.read(got)
        return got
    except Exception:
        return release.get("magnetUrl")


def _formats(files: list[qbit.TorrentFile]) -> str | None:
    return ",".join(sorted({suffix(f.path).lstrip(".") for f in files if suffix(f.path)})) or None


def _candidate(target: Target, release: dict[str, Any], found: Any, min_score: float) -> Candidate | None:
    name = release["title"]
    common = {"source": f"{release.get('indexer') or 'Prowlarr'} ({release.get('seeders') or 0} seeders)",
              "url": release.get("infoUrl") or release.get("commentUrl")}
    if isinstance(found, tuple):
        info_hash, files = found
        if (matched := match(target, files, min_score)) is None:
            return None
        dump, picked, score = matched
        return Candidate(
            candidate_id=json.dumps({"h": info_hash, "t": without_key(release["downloadUrl"]), "d": dump.name,
                                     "f": [[f.index, f.path] for f in picked]}),
            name=dump.name, dump_name=dump.name, format=_formats(picked), size=sum(f.size for f in picked),
            score=round(score, 3), notes=_notes(name, picked), **common)

    # A magnet link only: offered on the name alone, and checked once qBittorrent has the file list.
    magnet = found if isinstance(found, str) else release.get("magnetUrl")
    info_hash = release.get("infoHash") or (qbit.magnet_hash(magnet) if magnet else None)
    if not magnet or not info_hash:
        return None
    return Candidate(candidate_id=json.dumps({"h": info_hash.lower(), "m": magnet, "d": None, "f": None}), name=name,
                     score=round(0.8 * title_score(target, name), 3),
                     notes=f"From the torrent {name}. It's a magnet link, so which of its files are the game is "
                           f"checked once qBittorrent has its file list.", **common)


def _notes(release: str, picked: list[qbit.TorrentFile]) -> str:
    shown = "\n".join(f"- {f.path}" for f in picked[:20]) + ("\n…" if len(picked) > 20 else "")
    return f"From the torrent {release}, just these files:\n{shown}"


# ---- Fetch ----

def fetch(job: Job, candidate_id: str, target: Target | None, directory: Path, settings: dict[str, Any]) -> list[dict[str, Any]]:
    """Downloads the dump's files from the torrent with qBittorrent, into staging."""
    chosen = json.loads(candidate_id)

    def source() -> bytes | str:
        # Only fetched when qBittorrent hasn't the torrent already.
        if chosen.get("t"):
            with Prowlarr(settings) as prowlarr:
                return prowlarr.torrent(chosen["t"])
        return chosen["m"]

    min_score = float(settings.get("minScore", 0.6))
    return qbit.fetch_torrent(job, chosen["h"], source, lambda files: _pick(chosen, files, target, min_score), directory,
                              settings)


def _pick(chosen: dict[str, Any], files: list[qbit.TorrentFile], target: Target | None,
          min_score: float) -> tuple[str | None, list[int]]:
    """The dump's name and its files' indexes: those found when searching, or for a magnet link, found now that
    qBittorrent has its file list."""
    if chosen.get("f"):
        return chosen.get("d"), [index for index, _ in chosen["f"]]
    if target is None:
        raise RuntimeError("Romdex didn't say which game it wants from the torrent.")
    if (matched := match(target, files, min_score)) is None:
        raise RuntimeError(f"The torrent doesn't have a dump of {target.title}.")
    dump, picked, _ = matched
    return dump.name, [f.index for f in picked]
