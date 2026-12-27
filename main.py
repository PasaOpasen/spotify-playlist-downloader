#!/usr/bin/env python3
"""Скачивание одного или нескольких публичных плейлистов Spotify по ссылке.

Spotify не отдаёт аудиофайлы, поэтому список треков читается с публичной
страницы плейлиста, а звук берётся с YouTube. Треки качаются по одному, с паузой
между запросами. Если публичный embed обрезает список, скрипт дочитывает
остальные треки тем же способом, что и веб-плеер Spotify.
"""

from __future__ import annotations

import argparse
import html
import json
import os
import re
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import List, Optional, Sequence
from urllib.parse import urlparse

import yt_dlp
from yt_dlp.cookies import SUPPORTED_BROWSERS, SUPPORTED_KEYRINGS
from yt_dlp.utils import DownloadError, YoutubeDLError

SPOTIFY_ID_RE = re.compile(r"^[A-Za-z0-9]{22}$")
PLAYLIST_PATH_RE = re.compile(r"/playlist/([A-Za-z0-9]{22})", re.IGNORECASE)
PLAYLIST_URI_RE = re.compile(r"^spotify:playlist:([A-Za-z0-9]{22})$", re.IGNORECASE)
NEXT_DATA_RE = re.compile(
    r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
    re.DOTALL,
)
UNSAFE_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f]')
AUDIO_SUFFIXES = {".aac", ".flac", ".m4a", ".mp3", ".ogg", ".opus", ".wav", ".weba", ".webm"}
TRACK_NUMBER_PREFIX_RE = re.compile(r"^\d+[\.\)\-_ ]+")
EMBED_TRACK_LIMITS = {50, 100}
PATHFINDER_URL = "https://api-partner.spotify.com/pathfinder/v2/query"
PATHFINDER_PAGE_SIZE = 100
DEFAULT_PLAYLIST_HASH = "5c94045b048151be305a86df3e5c339309cbe07082e2f7975dbf14b055b06e6b"
WEB_PLAYER_RE = re.compile(
    r"https://open\.spotifycdn\.com/cdn/build/web-player/web-player\.[0-9a-f]+\.js"
)
PLAYLIST_HASH_RE = re.compile(r'"fetchPlaylistContents","query","([0-9a-f]{64})"')
USER_AGENT = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)
BAD_MATCH_RE = re.compile(
    r"\b(karaoke|nightcore|slowed|reverb|8d audio|cover|tribute|instrumental|"
    r"lyrics?|letra|remix|live|sped up|speed up|traducida|traducido|demo)\b",
    re.IGNORECASE,
)
GOOD_MATCH_RE = re.compile(
    r"\b(official audio|audio oficial|official video|visualizer|topic)\b",
    re.IGNORECASE,
)

DEFAULT_TIMEOUT = 120.0
DEFAULT_DELAY = 8.0
DEFAULT_OUTPUT = "downloads"
REQUEST_SLEEP_SECONDS = 2.0
_JS_RUNTIME_SPECS = (
    ("deno", ("deno",), (2, 3, 0), None),
    ("node", ("node", "nodejs"), (22, 0, 0), None),
    ("quickjs", ("qjs",), (), None),
    ("bun", ("bun",), (1, 2, 11), (1, 3, 14)),
)
_BROWSER_SPEC_RE = re.compile(
    r"""(?x)
    (?P<name>[^+:]+)
    (?:\s*\+\s*(?P<keyring>[^:]+))?
    (?:\s*:\s*(?!:)(?P<profile>.+?))?
    (?:\s*::\s*(?P<container>.+))?
    """
)
BrowserCookies = tuple[str, str | None, str | None, str | None]


@dataclass(frozen=True)
class SpotifyTrack:
    track_id: str
    title: str
    artists: str
    duration_ms: Optional[int]
    playable: bool

    @property
    def label(self) -> str:
        if self.artists:
            return f"{self.artists} - {self.title}"
        return self.title

    @property
    def duration_sec(self) -> Optional[float]:
        if self.duration_ms is None:
            return None
        return self.duration_ms / 1000.0


@dataclass
class PlaylistResult:
    playlist_id: str
    title: str
    ok: int = 0
    copied: int = 0
    skipped: int = 0
    failed: int = 0
    error: Optional[str] = None


def parse_playlist_id(value: str) -> str:
    value = value.strip()
    uri_match = PLAYLIST_URI_RE.fullmatch(value)
    if uri_match:
        return uri_match.group(1)
    if SPOTIFY_ID_RE.fullmatch(value):
        return value
    parsed = urlparse(value)
    host = (parsed.netloc or "").lower()
    if host and "spotify.com" not in host:
        raise ValueError(f"Ожидалась ссылка на open.spotify.com, получено: {value}")
    match = PLAYLIST_PATH_RE.search(parsed.path or value)
    if not match:
        raise ValueError(
            "Не удалось вытащить ID плейлиста. Пример: "
            "https://open.spotify.com/playlist/37i9dQZF1DXcBWIGoYBM5M"
        )
    return match.group(1)


def sanitize_filename(name: str, max_len: int = 120) -> str:
    name = UNSAFE_FILENAME_RE.sub("_", name).strip(" .")
    name = re.sub(r"\s+", " ", name)
    if not name:
        name = "track"
    return name[:max_len]


def clean_text(value: str) -> str:
    text = html.unescape(value or "").replace("\xa0", " ")
    return re.sub(r"\s+", " ", text).strip()


def http_get(url: str, timeout: float) -> str:
    request = urllib.request.Request(
        url,
        headers={
            "User-Agent": USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.8,ru;q=0.6",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        if exc.code in {401, 403, 404}:
            raise FileNotFoundError("плейлист не найден или закрыт") from exc
        raise


def parse_next_data(page_html: str) -> dict:
    match = NEXT_DATA_RE.search(page_html)
    if not match:
        raise RuntimeError("Spotify не вернул данные плейлиста. Возможно, страница изменилась.")
    data = json.loads(match.group(1))
    if not isinstance(data, dict):
        raise RuntimeError("Не удалось разобрать публичную страницу плейлиста.")
    return data


def extract_entity(page_html: str) -> dict:
    data = parse_next_data(page_html)
    page_props = data.get("props", {}).get("pageProps", {})
    state = page_props.get("state", {}) if isinstance(page_props, dict) else {}
    entity = {}
    if isinstance(state, dict):
        entity = (state.get("data") or {}).get("entity") or {}
    if not entity and isinstance(page_props, dict):
        entity = page_props.get("entity") or {}
    if not isinstance(entity, dict) or not entity:
        raise RuntimeError("Не удалось разобрать публичную страницу плейлиста.")
    return entity


def extract_anon_token(page_html: str) -> Optional[str]:
    data = parse_next_data(page_html)
    page_props = data.get("props", {}).get("pageProps", {})
    state = page_props.get("state", {}) if isinstance(page_props, dict) else {}
    settings = state.get("settings", {}) if isinstance(state, dict) else {}
    session = settings.get("session", {}) if isinstance(settings, dict) else {}
    token = session.get("accessToken") if isinstance(session, dict) else None
    if isinstance(token, str) and token.strip():
        return token.strip()
    return None


def tracks_from_embed(entity: dict) -> List[SpotifyTrack]:
    tracks: List[SpotifyTrack] = []
    for item in entity.get("trackList") or []:
        if not isinstance(item, dict):
            continue
        uri = str(item.get("uri") or "")
        track_id = uri.split(":")[-1] if uri.startswith("spotify:track:") else ""
        title_text = clean_text(item.get("title") or item.get("name") or "")
        if not title_text:
            continue
        duration = item.get("duration")
        tracks.append(
            SpotifyTrack(
                track_id=track_id or title_text,
                title=title_text,
                artists=clean_text(item.get("subtitle") or ""),
                duration_ms=int(duration) if isinstance(duration, (int, float)) else None,
                playable=item.get("isPlayable", True) is not False,
            )
        )
    return tracks


def http_post_json(url: str, payload: dict, timeout: float, headers: dict) -> dict:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:
        return json.loads(response.read().decode("utf-8", "replace"))


def discover_playlist_hash(timeout: float) -> Optional[str]:
    try:
        shell = http_get("https://open.spotify.com/", timeout)
    except Exception:
        return None
    match = WEB_PLAYER_RE.search(shell)
    if not match:
        return None
    try:
        bundle = http_get(match.group(0), timeout)
    except Exception:
        return None
    found = PLAYLIST_HASH_RE.search(bundle)
    return found.group(1) if found else None


def pathfinder_page(
    token: str,
    playlist_id: str,
    offset: int,
    query_hash: str,
    timeout: float,
) -> dict:
    payload = {
        "operationName": "fetchPlaylistContents",
        "variables": {
            "uri": f"spotify:playlist:{playlist_id}",
            "offset": offset,
            "limit": PATHFINDER_PAGE_SIZE,
        },
        "extensions": {"persistedQuery": {"version": 1, "sha256Hash": query_hash}},
    }
    return http_post_json(
        PATHFINDER_URL,
        payload,
        timeout,
        {
            "User-Agent": USER_AGENT,
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "app-platform": "WebPlayer",
        },
    )


def pathfinder_errors(payload: dict) -> str:
    errors = payload.get("errors")
    if not errors:
        return ""
    return json.dumps(errors, ensure_ascii=False)


def track_from_pathfinder(item: dict) -> Optional[SpotifyTrack]:
    data = ((item.get("itemV2") or {}).get("data") or {}) if isinstance(item, dict) else {}
    if not isinstance(data, dict):
        return None
    uri = str(data.get("uri") or "")
    if uri.startswith("spotify:local:") or data.get("__typename") not in {None, "Track"}:
        return None
    title_text = clean_text(data.get("name") or "")
    if not title_text:
        return None
    artists = []
    for artist in ((data.get("artists") or {}).get("items") or []):
        name = clean_text(((artist.get("profile") or {}).get("name") or ""))
        if name:
            artists.append(name)
    duration = ((data.get("trackDuration") or {}).get("totalMilliseconds"))
    playability = data.get("playability") or {}
    playable = True
    if isinstance(playability, dict) and playability.get("playable") is False:
        playable = False
    track_id = uri.split(":")[-1] if uri.startswith("spotify:track:") else title_text
    return SpotifyTrack(
        track_id=track_id,
        title=title_text,
        artists=", ".join(artists),
        duration_ms=int(duration) if isinstance(duration, (int, float)) else None,
        playable=playable,
    )


def fetch_playlist_pathfinder(
    playlist_id: str,
    token: str,
    timeout: float,
    delay: float,
) -> tuple[str, List[SpotifyTrack]]:
    query_hash = DEFAULT_PLAYLIST_HASH
    healed = False
    title = playlist_id
    tracks: List[SpotifyTrack] = []
    offset = 0
    total: Optional[int] = None

    while total is None or offset < total:
        payload = pathfinder_page(token, playlist_id, offset, query_hash, timeout)
        errors = pathfinder_errors(payload)
        if errors:
            if "PersistedQueryNotFound" in errors and not healed:
                fresh = discover_playlist_hash(timeout)
                if not fresh:
                    raise RuntimeError("Spotify сменил формат запроса плейлиста")
                query_hash = fresh
                healed = True
                continue
            raise RuntimeError(f"Spotify не отдал полный список треков: {errors[:200]}")

        playlist = ((payload.get("data") or {}).get("playlistV2") or {})
        content = playlist.get("content") or {}
        items = content.get("items") or []
        if title == playlist_id:
            title = clean_text(playlist.get("name") or title)
        if total is None:
            total = int(content.get("totalCount") or 0)
        if not items:
            break
        for item in items:
            track = track_from_pathfinder(item)
            if track is not None:
                tracks.append(track)
        offset += len(items)
        if total is not None and offset < total:
            time.sleep(delay)
    return title, tracks


def fetch_playlist(playlist_id: str, timeout: float, delay: float = 0.0) -> tuple[str, List[SpotifyTrack], bool]:
    page_html = http_get(f"https://open.spotify.com/embed/playlist/{playlist_id}", timeout)
    entity = extract_entity(page_html)
    title = clean_text(entity.get("name") or entity.get("title") or playlist_id)
    embed_tracks = tracks_from_embed(entity)
    token = extract_anon_token(page_html)

    if token:
        try:
            full_title, full_tracks = fetch_playlist_pathfinder(playlist_id, token, timeout, delay)
            if full_tracks:
                resolved = full_title if full_title and full_title != playlist_id else title
                return resolved, full_tracks, False
        except Exception as exc:
            print(f"  полный список через Spotify получить не удалось: {exc}")

    truncated = len(embed_tracks) in EMBED_TRACK_LIMITS
    return title, embed_tracks, truncated


def parse_browser_spec(spec: str) -> BrowserCookies:
    match = _BROWSER_SPEC_RE.fullmatch(spec.strip())
    if match is None:
        raise ValueError(
            f"непонятная спецификация браузера: {spec}. "
            "Ожидается BROWSER[+KEYRING][:PROFILE][::CONTAINER], например firefox"
        )
    browser_name, keyring, profile, container = match.group("name", "keyring", "profile", "container")
    browser_name = browser_name.lower()
    if browser_name not in SUPPORTED_BROWSERS:
        names = ", ".join(sorted(SUPPORTED_BROWSERS))
        raise ValueError(f"браузер «{browser_name}» не поддерживается. Доступны: {names}")
    if keyring is not None:
        keyring = keyring.upper()
        if keyring not in SUPPORTED_KEYRINGS:
            names = ", ".join(sorted(name.lower() for name in SUPPORTED_KEYRINGS))
            raise ValueError(f"связка ключей «{keyring}» не поддерживается. Доступны: {names}")
    return browser_name, profile, keyring, container


def _browser_spec_arg(value: str) -> BrowserCookies:
    try:
        return parse_browser_spec(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(str(exc)) from exc


def _parse_version(text: str) -> tuple[int, ...]:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    if match is None:
        return ()
    return tuple(int(part) for part in match.groups())


def _version_ok(version: tuple[int, ...], minimum: tuple[int, ...], maximum: tuple[int, ...] | None) -> bool:
    if not version or not minimum:
        return True
    if version < minimum:
        return False
    return maximum is None or version <= maximum


def _runtime_version(path: str) -> tuple[int, ...]:
    try:
        completed = subprocess.run(
            [path, "--version"],
            check=False,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ()
    return _parse_version(f"{completed.stdout}\n{completed.stderr}")


def find_js_runtimes() -> dict[str, dict[str, str]]:
    found: dict[str, dict[str, str]] = {}
    extra_dirs = [
        Path.home() / ".deno" / "bin",
        Path.home() / ".local" / "bin",
        Path(__file__).resolve().parent / ".tools",
    ]
    for name, binaries, minimum, maximum in _JS_RUNTIME_SPECS:
        path = None
        for binary in binaries:
            located = shutil.which(binary)
            if located:
                path = located
                break
            for directory in extra_dirs:
                candidate = directory / binary
                if candidate.is_file() and os.access(candidate, os.X_OK):
                    path = str(candidate)
                    break
            if path:
                break
        if path is None:
            continue
        if not _version_ok(_runtime_version(path), minimum, maximum):
            continue
        found[name] = {"path": path}
    return found


def ejs_package_available() -> bool:
    try:
        import yt_dlp_ejs  # noqa: F401
    except ImportError:
        return False
    return True


def pot_server_home() -> Path | None:
    candidates = (
        Path.home() / "bgutil-ytdlp-pot-provider" / "server",
        Path.home() / ".local" / "share" / "bgutil-ytdlp-pot-provider" / "server",
        Path(__file__).resolve().parent / "bgutil-ytdlp-pot-provider" / "server",
    )
    for path in candidates:
        if (path / "src" / "generate_once.ts").is_file():
            return path
    return None


def ydl_options(
    output: Path,
    timeout: float,
    *,
    cookiefile: str | None = None,
    cookiesfrombrowser: BrowserCookies | None = None,
    js_runtimes: dict[str, dict[str, str]] | None = None,
    remote_components: list[str] | None = None,
    skip_download: bool = False,
) -> dict:
    options: dict = {
        "noplaylist": True,
        "retries": 3,
        "fragment_retries": 3,
        "socket_timeout": timeout,
        "sleep_interval_requests": REQUEST_SLEEP_SECONDS,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "windowsfilenames": True,
        "format": "best[acodec!=none][vcodec!=none][protocol^=http]/18/bestaudio/best",
        "http_chunk_size": 1024 * 1024,
        "postprocessors": [{"key": "FFmpegExtractAudio", "preferredcodec": "best"}],
        "outtmpl": str(output / "%(id)s.%(ext)s"),
        "overwrites": True,
        "skip_download": skip_download,
    }
    if cookiefile:
        options["cookiefile"] = cookiefile
    if cookiesfrombrowser:
        options["cookiesfrombrowser"] = cookiesfrombrowser
    if js_runtimes:
        options["js_runtimes"] = js_runtimes
    if remote_components:
        options["remote_components"] = remote_components
    extractor_args: dict = {}
    youtube_args: dict[str, list[str]] = {}
    if server := pot_server_home():
        extractor_args["youtubepot-bgutilscript"] = {"server_home": [str(server)]}
        youtube_args["player_client"] = ["mweb"]
    if youtube_args:
        extractor_args["youtube"] = youtube_args
    if extractor_args:
        options["extractor_args"] = extractor_args
    return options


def normalize(text: str) -> str:
    text = clean_text(text).casefold()
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def score_candidate(track: SpotifyTrack, entry: dict) -> float:
    title = normalize(str(entry.get("title") or ""))
    channel = normalize(str(entry.get("channel") or entry.get("uploader") or ""))
    wanted_title = normalize(track.title)
    wanted_artists = normalize(track.artists)
    score = 0.0
    if wanted_title and wanted_title in title:
        score += 5.0
    if wanted_artists:
        artist_hit = any(part and (part in title or part in channel) for part in wanted_artists.split())
        if artist_hit:
            score += 2.0
        first_artist = normalize(track.artists.split(",")[0])
        if first_artist and (first_artist in title or first_artist in channel):
            score += 2.0
        if first_artist and channel == first_artist:
            score += 3.0
    duration = entry.get("duration")
    if track.duration_sec and isinstance(duration, (int, float)):
        delta = abs(float(duration) - track.duration_sec)
        if delta <= 3:
            score += 6.0
        elif delta <= 8:
            score += 4.0
        elif delta <= 20:
            score += 1.0
        else:
            score -= min(8.0, delta / 15.0)
    if channel.endswith(" topic") or channel.endswith("- topic"):
        score += 2.5
    haystack = f"{entry.get('title') or ''} {entry.get('channel') or ''}"
    if GOOD_MATCH_RE.search(haystack):
        score += 2.0
    if BAD_MATCH_RE.search(haystack) and not BAD_MATCH_RE.search(track.title):
        score -= 6.0
    return score


def search_youtube(track: SpotifyTrack, options: dict) -> dict:
    first_artist = track.artists.split(",")[0].strip() if track.artists else ""
    search_text = f"{first_artist} - {track.title}" if first_artist else track.title
    queries = [
        f"ytsearch8:{search_text} official audio",
        f"ytsearch8:{search_text}",
    ]
    entries = []
    seen_ids = set()
    with yt_dlp.YoutubeDL({**options, "skip_download": True, "extract_flat": True}) as ydl:
        for query in queries:
            info = ydl.extract_info(query, download=False)
            for entry in (info or {}).get("entries") or []:
                if not entry or not entry.get("id") or entry["id"] in seen_ids:
                    continue
                seen_ids.add(entry["id"])
                entries.append(entry)
            if entries:
                ranked = sorted(entries, key=lambda entry: score_candidate(track, entry), reverse=True)
                if score_candidate(track, ranked[0]) >= 12:
                    break
    if not entries:
        raise DownloadError("YouTube не нашёл подходящий ролик")
    ranked = sorted(entries, key=lambda entry: score_candidate(track, entry), reverse=True)
    best = ranked[0]
    if not best.get("id"):
        raise DownloadError("У найденного ролика нет id")
    return best


def download_youtube_audio(video_id: str, temp_dir: Path, options: dict) -> Path:
    temp_dir.mkdir(parents=True, exist_ok=True)
    for leftover in temp_dir.glob("*"):
        if leftover.is_file():
            leftover.unlink()
    url = f"https://www.youtube.com/watch?v={video_id}"
    download_options = {
        **options,
        "outtmpl": str(temp_dir / "%(id)s.%(ext)s"),
        "paths": {"home": str(temp_dir)},
    }
    with yt_dlp.YoutubeDL(download_options) as ydl:
        ydl.download([url])
    files = [
        path
        for path in temp_dir.iterdir()
        if path.is_file() and path.suffix.lower() in AUDIO_SUFFIXES
    ]
    if not files:
        raise DownloadError("Загрузка закончилась, но звуковой файл не появился")
    files.sort(key=lambda path: path.stat().st_mtime, reverse=True)
    return files[0]


def is_usable_audio(path: Path) -> bool:
    if not path.is_file() or path.suffix.lower() not in AUDIO_SUFFIXES:
        return False
    try:
        return path.stat().st_size > 0
    except OSError:
        return False


def normalized_stem(stem: str) -> str:
    return sanitize_filename(TRACK_NUMBER_PREFIX_RE.sub("", stem)).casefold()


def stem_matches_label(stem: str, label: str) -> bool:
    suffix_label = sanitize_filename(label)
    if stem == suffix_label or stem.endswith(label) or stem.endswith(suffix_label):
        return True
    return normalized_stem(stem) == normalized_stem(label)


def find_existing(target_dir: Path, label: str) -> Optional[Path]:
    for path in target_dir.glob("*"):
        if is_usable_audio(path) and stem_matches_label(path.stem, label):
            return path
    return None


def resolve_extra_sources(paths: Optional[Sequence[Path]]) -> List[Path]:
    resolved: List[Path] = []
    for raw in paths or []:
        folder = raw.expanduser()
        if not folder.is_dir():
            raise SystemExit(f"Папка --extra-sources не найдена: {folder}")
        resolved.append(folder)
    return resolved


def collect_extra_source_files(sources: Sequence[Path]) -> List[Path]:
    files: List[Path] = []
    seen = set()
    for source in sources:
        for path in source.rglob("*"):
            if not is_usable_audio(path):
                continue
            key = path.resolve()
            if key in seen:
                continue
            seen.add(key)
            files.append(path)
    return files


def find_extra_source(files: Sequence[Path], label: str) -> Optional[Path]:
    for path in files:
        if stem_matches_label(path.stem, label):
            return path
    return None


def copy_local_track(source: Path, destination: Path) -> None:
    destination.parent.mkdir(parents=True, exist_ok=True)
    if source.resolve() == destination.resolve():
        return
    shutil.copy2(source, destination)


def unique_playlist_refs(refs: Sequence[str]) -> List[str]:
    seen = set()
    unique: List[str] = []
    for ref in refs:
        playlist_id = parse_playlist_id(ref)
        if playlist_id in seen:
            print(f"Пропускаю повтор: {ref}")
            continue
        seen.add(playlist_id)
        unique.append(ref)
    return unique


def download_playlist(
    playlist_ref: str,
    output_dir: Path,
    timeout: float,
    delay: float,
    skip_existing: bool,
    numerate_songs: bool,
    ydl_base: dict,
    extra_files: Optional[Sequence[Path]] = None,
) -> PlaylistResult:
    playlist_id = parse_playlist_id(playlist_ref)
    result = PlaylistResult(playlist_id=playlist_id, title=playlist_id)

    print(f"Плейлист {playlist_id}: запрашиваю метаданные...")
    try:
        title, tracks, truncated = fetch_playlist(playlist_id, timeout, delay)
    except FileNotFoundError:
        result.error = "не найден"
        print(f"  плейлист {playlist_id} не найден или закрыт, пропускаю")
        return result

    result.title = title or playlist_id
    folder_name = sanitize_filename(result.title or f"playlist_{playlist_id}")
    target_dir = output_dir / folder_name
    target_dir.mkdir(parents=True, exist_ok=True)
    temp_dir = target_dir / ".tmp"

    if not tracks:
        result.error = "нет треков"
        print("  в плейлисте нет треков, пропускаю")
        return result

    print(f"{result.title}: {len(tracks)} треков → {target_dir}")
    if truncated:
        print("  удалось прочитать только начало плейлиста, остальные треки в этот запуск не попадут")
    width = max(2, len(str(len(tracks))))
    extra_files = extra_files or []

    for index, track in enumerate(tracks, start=1):
        prefix = f"{index:0{width}d}"
        label = track.label
        print(f"[{prefix}/{len(tracks)}] {label}")

        existing = find_existing(target_dir, label)
        if skip_existing and existing is not None:
            print(f"  уже есть: {existing.name}")
            result.skipped += 1
            continue

        local_copy = None if existing is not None else find_extra_source(extra_files, label)
        if local_copy is not None:
            filename = sanitize_filename(f"{prefix}. {label}" if numerate_songs else label) + local_copy.suffix.lower()
            destination = target_dir / filename
            try:
                copy_local_track(local_copy, destination)
            except Exception as exc:
                print(f"  ошибка копирования: {exc}")
                result.failed += 1
                continue
            print(f"  скопировано из {local_copy}: {destination.name}")
            result.copied += 1
            continue

        if not track.playable:
            print("  трек недоступен")
            result.failed += 1
            continue

        time.sleep(delay)
        try:
            match = search_youtube(track, ydl_base)
        except Exception as exc:
            print(f"  не удалось найти на YouTube: {exc}")
            result.failed += 1
            time.sleep(delay)
            continue

        video_id = str(match["id"])
        video_title = str(match.get("title") or video_id)
        print(f"  YouTube: {video_title}")
        time.sleep(delay)
        try:
            downloaded = download_youtube_audio(video_id, temp_dir, ydl_base)
        except Exception as exc:
            print(f"  ошибка скачивания: {exc}")
            result.failed += 1
            time.sleep(delay)
            continue

        filename = sanitize_filename(f"{prefix}. {label}" if numerate_songs else label) + downloaded.suffix.lower()
        destination = target_dir / filename
        if destination.exists() and not skip_existing:
            destination.unlink()
        downloaded.replace(destination)
        print(f"  сохранено: {destination.name}")
        result.ok += 1
        time.sleep(delay)

    if temp_dir.exists():
        shutil.rmtree(temp_dir, ignore_errors=True)

    print(
        f"Плейлист «{result.title}»: скачано {result.ok}, "
        f"скопировано {result.copied}, пропущено {result.skipped}, ошибок {result.failed}"
    )
    return result


def download_playlists(
    playlist_refs: Sequence[str],
    output_dir: Path,
    timeout: float,
    delay: float,
    skip_existing: bool,
    numerate_songs: bool,
    cookiefile: str | None,
    cookiesfrombrowser: BrowserCookies | None,
    extra_sources: Optional[Sequence[Path]] = None,
) -> List[PlaylistResult]:
    js_runtimes = find_js_runtimes()
    if not js_runtimes:
        raise SystemExit(
            "Не найден JavaScript-движок. Без него YouTube не отдаёт звук.\n"
            "Поставьте Deno 2.3+ или Node.js 22+ и повторите запуск."
        )
    if shutil.which("ffmpeg") is None:
        raise SystemExit("Не найден ffmpeg. Он нужен, чтобы вырезать звук из скачанного файла.")

    print("JavaScript: " + ", ".join(f"{name} ({cfg['path']})" for name, cfg in js_runtimes.items()))
    if server := pot_server_home():
        print(f"PO-токен: {server}")

    refs = unique_playlist_refs(playlist_refs)
    extra_dirs = resolve_extra_sources(extra_sources)
    extra_files = collect_extra_source_files(extra_dirs)
    if extra_dirs:
        print(f"Дополнительные источники: {len(extra_files)} непустых аудиофайлов")
    results: List[PlaylistResult] = []
    remote_components = None if ejs_package_available() else ["ejs:github"]
    ydl_base = ydl_options(
        output_dir,
        timeout,
        cookiefile=cookiefile,
        cookiesfrombrowser=cookiesfrombrowser,
        js_runtimes=js_runtimes,
        remote_components=remote_components,
    )

    for index, playlist_ref in enumerate(refs, start=1):
        print(f"\n=== Плейлист {index}/{len(refs)}: {playlist_ref} ===")
        try:
            result = download_playlist(
                playlist_ref=playlist_ref,
                output_dir=output_dir,
                timeout=timeout,
                delay=delay,
                skip_existing=skip_existing,
                numerate_songs=numerate_songs,
                ydl_base=ydl_base,
                extra_files=extra_files,
            )
        except Exception as exc:
            playlist_id = parse_playlist_id(playlist_ref)
            result = PlaylistResult(playlist_id=playlist_id, title=playlist_id, error=str(exc))
            print(f"  ошибка плейлиста {playlist_id}: {exc}")
        results.append(result)
        if index < len(refs):
            time.sleep(delay)

    print("\n=== Итого ===")
    for result in results:
        status = result.error or (
            f"скачано {result.ok}, скопировано {result.copied}, "
            f"пропущено {result.skipped}, ошибок {result.failed}"
        )
        print(f"{result.title} ({result.playlist_id}): {status}")
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Скачать один или несколько публичных плейлистов Spotify. "
            "Список треков берётся со Spotify, звук — с YouTube."
        )
    )
    parser.add_argument(
        "playlists",
        nargs="+",
        metavar="PLAYLIST",
        help="Ссылка, URI или ID плейлиста; можно указать несколько через пробел",
    )
    parser.add_argument(
        "-o",
        "--output",
        type=Path,
        default=Path(DEFAULT_OUTPUT),
        help=f"Каталог для сохранения (по умолчанию {DEFAULT_OUTPUT})",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT,
        help=f"Таймаут HTTP в секундах (по умолчанию {DEFAULT_TIMEOUT:.0f})",
    )
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"Пауза между запросами/треками в секундах (по умолчанию {DEFAULT_DELAY:.0f})",
    )
    parser.add_argument(
        "--numerate-songs",
        action="store_true",
        help="Добавлять ли номер песни в начало её названия",
    )
    parser.add_argument(
        "--no-skip-existing",
        action="store_true",
        help="Качать заново даже если файл уже есть",
    )
    parser.add_argument(
        "--extra-sources",
        action="append",
        type=Path,
        default=[],
        metavar="DIR",
        help="Папка с уже имеющимися песнями; флаг можно указать несколько раз",
    )
    parser.add_argument("--cookies", type=Path, help="Файл cookies YouTube в формате Netscape")
    browsers = ", ".join(sorted(SUPPORTED_BROWSERS))
    parser.add_argument(
        "--cookies-from-browser",
        type=_browser_spec_arg,
        metavar="BROWSER[+KEYRING][:PROFILE][::CONTAINER]",
        help=f"Взять cookies YouTube из браузера. Браузеры: {browsers}",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    if hasattr(sys.stderr, "reconfigure"):
        sys.stderr.reconfigure(encoding="utf-8")
    args = build_parser().parse_args(argv)
    cookiefile = None
    if args.cookies is not None:
        cookie_path = args.cookies.expanduser()
        if not cookie_path.is_file():
            raise SystemExit(f"Файл cookies не найден: {cookie_path}")
        cookiefile = str(cookie_path)
    try:
        download_playlists(
            playlist_refs=args.playlists,
            output_dir=args.output,
            timeout=args.timeout,
            delay=args.delay,
            skip_existing=not args.no_skip_existing,
            numerate_songs=args.numerate_songs,
            cookiefile=cookiefile,
            cookiesfrombrowser=args.cookies_from_browser,
            extra_sources=args.extra_sources,
        )
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    except YoutubeDLError as exc:
        raise SystemExit(str(exc)) from exc


if __name__ == "__main__":
    main()
