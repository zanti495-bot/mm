import difflib
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp

logger = logging.getLogger(__name__)
SEARCH_PREFIXES = ("ytsearch1:", "scsearch1:")


@dataclass(frozen=True)
class Track:
    title: str
    artist: str | None
    duration: float | None
    url: str
    source: str


class TrackNotFoundError(Exception):
    pass


class AudioFileNotCreatedError(Exception):
    pass


def _ydl_options(**options: object) -> dict:
    return {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "socket_timeout": 30,
        "retries": 2,
        **options,
    }


def search_track(
    query: str,
    *,
    socket_timeout: int = 30,
    retries: int = 2,
) -> Track:
    with yt_dlp.YoutubeDL(
        _ydl_options(socket_timeout=socket_timeout, retries=retries)
    ) as ydl:
        candidates, errors = _search_candidates(ydl, query)

    if candidates:
        return _most_relevant_track(query, candidates)
    if errors:
        raise errors[-1]
    raise TrackNotFoundError


def _search_candidates(
    ydl: yt_dlp.YoutubeDL,
    query: str,
) -> tuple[list[Track], list[yt_dlp.utils.DownloadError]]:
    parsed_url = urlparse(query)
    if parsed_url.scheme in {"http", "https"} and parsed_url.netloc:
        result = ydl.extract_info(query, download=False)
        entries = result.get("entries") if result else None
        entry = next((item for item in entries or [] if item), result)
        if not entry:
            raise TrackNotFoundError
        return [_track_from_entry(entry, query, _source_name(query))], []

    candidates: list[Track] = []
    errors: list[yt_dlp.utils.DownloadError] = []
    for prefix in SEARCH_PREFIXES:
        try:
            result = ydl.extract_info(f"{prefix}{query}", download=False)
        except yt_dlp.utils.DownloadError as error:
            logger.warning(
                "Search failed for %s; trying the next provider: %s",
                prefix,
                error,
            )
            errors.append(error)
            continue

        entries = result.get("entries") if result else None
        entry = next((item for item in entries or [] if item), None)
        if entry:
            source = "YouTube" if prefix.startswith("yt") else "SoundCloud"
            candidates.append(_track_from_entry(entry, query, source))
    return candidates, errors


def _most_relevant_track(query: str, candidates: list[Track]) -> Track:
    normalized_query = _normalize(query)
    return max(
        candidates,
        key=lambda track: difflib.SequenceMatcher(
            None,
            normalized_query,
            _normalize(f"{track.title} {track.artist or ''}"),
        ).ratio(),
    )


def _mp3_stream_url(info: dict) -> str:
    formats = info.get("formats") or []
    audio_formats = [
        item
        for item in formats
        if item.get("url")
        and item.get("ext") == "mp3"
        and item.get("vcodec") == "none"
        and (item.get("acodec") or "").startswith("mp3")
        and urlparse(item["url"]).scheme in {"http", "https"}
    ]
    if not audio_formats:
        raise TrackNotFoundError("No direct HTTP MP3 stream was found.")

    best_format = max(
        audio_formats,
        key=lambda item: (
            item.get("abr") or 0,
            item.get("tbr") or 0,
            item.get("quality") or 0,
        ),
    )
    return best_format["url"]


def search_inline_audio(query: str) -> tuple[Track, str]:
    with yt_dlp.YoutubeDL(
        _ydl_options(socket_timeout=3, retries=0)
    ) as ydl:
        candidates, errors = _search_candidates(ydl, query)
        if not candidates:
            if errors:
                raise errors[-1]
            raise TrackNotFoundError

        ranked_candidates: list[tuple[float, Track]] = []
        normalized_query = _normalize(query)
        for track in candidates:
            score = difflib.SequenceMatcher(
                None,
                normalized_query,
                _normalize(f"{track.title} {track.artist or ''}"),
            ).ratio()
            ranked_candidates.append((score, track))

        for _, track in sorted(ranked_candidates, reverse=True, key=lambda item: item[0]):
            if track.duration is None:
                continue
            try:
                info = ydl.extract_info(track.url, download=False)
                return track, _mp3_stream_url(info)
            except (yt_dlp.utils.DownloadError, TrackNotFoundError) as error:
                logger.info(
                    "Inline result unavailable from %s; trying another provider: %s",
                    track.source,
                    error,
                )
    raise TrackNotFoundError("No provider returned a direct MP3 audio stream.")


def _track_from_entry(entry: dict, query: str, source: str) -> Track:
    url = entry.get("webpage_url") or entry.get("original_url")
    if not url:
        raise TrackNotFoundError

    duration = entry.get("duration")
    if not isinstance(duration, (int, float)):
        duration = None

    artist = (
        entry.get("artist")
        or entry.get("creator")
        or entry.get("uploader")
        or entry.get("channel")
    )
    return Track(
        title=entry.get("title") or query,
        artist=artist,
        duration=duration,
        url=url,
        source=source,
    )


def _source_name(url: str) -> str:
    hostname = (urlparse(url).hostname or "").casefold()
    if "youtube" in hostname or hostname == "youtu.be":
        return "YouTube"
    if "soundcloud" in hostname:
        return "SoundCloud"
    return hostname or "Другой источник"


def _normalize(value: str) -> str:
    return re.sub(r"[^a-z0-9а-яё]+", " ", value.casefold()).strip()


def download_track(track: Track, directory: str) -> Path:
    options = _ydl_options(
        format="bestaudio/best",
        outtmpl=str(Path(directory) / "%(id)s.%(ext)s"),
        postprocessors=[
            {
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "0",
            }
        ],
    )
    with yt_dlp.YoutubeDL(options) as ydl:
        ydl.download([track.url])

    audio_files = list(Path(directory).glob("*.mp3"))
    if len(audio_files) != 1:
        raise AudioFileNotCreatedError
    return audio_files[0]
