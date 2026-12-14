import difflib
import hashlib
import html
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urljoin, urlparse

import yt_dlp
from yt_dlp.extractor.mailru import MailRuMusicSearchIE

logger = logging.getLogger(__name__)
SEARCH_PREFIXES = ("ytsearch1:", "scsearch1:")


@dataclass(frozen=True)
class Track:
    title: str
    artist: str | None
    duration: float | None
    url: str
    source: str
    download_url: str | None = None


class TrackNotFoundError(Exception):
    pass


class AudioFileNotCreatedError(Exception):
    pass


def track_cache_key(track: Track) -> str:
    identity = f"{track.source}\0{track.url}\0{track.title}\0{track.artist or ''}"
    return hashlib.sha256(identity.encode()).hexdigest()


def format_audio_caption(title: str, artist: str | None) -> str:
    metadata = f"{title} — {artist}" if artist else title
    cta = '<b><a href="https://t.me/musicat_bot">СКАЧАТЬ МУЗЫКУ</a></b>'
    metadata_limit = 1024 - len("\n\nСКАЧАТЬ МУЗЫКУ")
    return f"{html.escape(metadata[:metadata_limit])}\n\n{cta}"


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

    try:
        mailru_track = _search_mailru_track(ydl, query)
    except (yt_dlp.utils.DownloadError, yt_dlp.utils.ExtractorError) as error:
        logger.warning(
            "Search failed for Mail.ru Music; trying the results found so far: %s",
            error,
        )
        errors.append(
            error
            if isinstance(error, yt_dlp.utils.DownloadError)
            else yt_dlp.utils.DownloadError(str(error))
        )
    else:
        if mailru_track:
            candidates.append(mailru_track)
    return candidates, errors


def _search_mailru_track(ydl: yt_dlp.YoutubeDL, query: str) -> Track | None:
    search_url = "https://my.mail.ru/music/search/" + quote(query, safe="")
    extractor = MailRuMusicSearchIE(ydl)
    extractor.initialize()
    search = extractor._search(query, search_url, query, limit=1, offset=0)
    music_data = search.get("MusicData")
    if not music_data:
        return None

    entry = extractor._extract_track(music_data[0], fatal=False)
    if not entry:
        return None
    track_id = entry.get("id")
    if track_id:
        entry["webpage_url"] = f"https://my.mail.ru/music/songs/track-{track_id}"
    else:
        entry["webpage_url"] = search_url
    return _track_from_mailru_entry(entry, query)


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


def _track_from_entry(entry: dict, query: str, source: str) -> Track:
    if source == "Mail.ru Music":
        return _track_from_mailru_entry(entry, query)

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


def _track_from_mailru_entry(entry: dict, query: str) -> Track:
    url = entry.get("webpage_url") or entry.get("original_url")
    raw_download_url = entry.get("url")
    if not url or not raw_download_url:
        raise TrackNotFoundError
    download_url = urljoin("https://my.mail.ru", raw_download_url)
    if urlparse(download_url).scheme not in {"http", "https"}:
        raise TrackNotFoundError

    duration = entry.get("duration")
    if not isinstance(duration, (int, float)):
        duration = None

    artist = entry.get("artist") or entry.get("uploader")
    return Track(
        title=entry.get("track") or entry.get("title") or query,
        artist=artist,
        duration=duration,
        url=url,
        source="Mail.ru Music",
        download_url=download_url,
    )


def _source_name(url: str) -> str:
    hostname = (urlparse(url).hostname or "").casefold()
    if "youtube" in hostname or hostname == "youtu.be":
        return "YouTube"
    if "soundcloud" in hostname:
        return "SoundCloud"
    if hostname == "mail.ru" or hostname.endswith(".mail.ru"):
        return "Mail.ru Music"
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
        ydl.download([track.download_url or track.url])

    audio_files = list(Path(directory).glob("*.mp3"))
    if len(audio_files) != 1:
        raise AudioFileNotCreatedError
    return audio_files[0]
