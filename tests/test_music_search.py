import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

import yt_dlp

from music_bot.music import (
    Track,
    _search_mailru_track,
    download_track,
    search_track,
)


class MusicSearchTests(unittest.TestCase):
    def test_youtube_error_falls_back_to_soundcloud(self) -> None:
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.extract_info.side_effect = [
            yt_dlp.utils.DownloadError("YouTube blocked the request"),
            {
                "entries": [
                    {
                        "title": "Song",
                        "artist": "Artist",
                        "duration": 180,
                        "webpage_url": "https://soundcloud.com/artist/song",
                    }
                ]
            },
        ]

        with (
            patch("music_bot.music.yt_dlp.YoutubeDL", return_value=ydl),
            patch("music_bot.music._search_mailru_track", return_value=None),
        ):
            track = search_track("Song Artist")

        self.assertEqual(track.url, "https://soundcloud.com/artist/song")
        self.assertEqual(
            [call.args[0] for call in ydl.extract_info.call_args_list],
            ["ytsearch1:Song Artist", "scsearch1:Song Artist"],
        )

    def test_mailru_music_is_used_when_other_sources_fail(self) -> None:
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.extract_info.side_effect = [
            yt_dlp.utils.DownloadError("YouTube unavailable"),
            yt_dlp.utils.DownloadError("SoundCloud unavailable"),
        ]
        mailru_track = Track(
            title="Мама криминал",
            artist="Ногано",
            duration=233,
            url="https://my.mail.ru/music/search/%D0%BD%D0%BE%D0%B3%D0%B0%D0%BD%D0%BE",
            source="Mail.ru Music",
            download_url="https://stream.my.mail.ru/audio.mp3",
        )

        with (
            patch("music_bot.music.yt_dlp.YoutubeDL", return_value=ydl),
            patch("music_bot.music._search_mailru_track", return_value=mailru_track),
        ):
            track = search_track("ногано")

        self.assertEqual(track.title, "Мама криминал")
        self.assertEqual(track.artist, "Ногано")
        self.assertEqual(track.source, "Mail.ru Music")
        self.assertEqual(track.download_url, "https://stream.my.mail.ru/audio.mp3")

    def test_mailru_download_uses_resolved_audio_url(self) -> None:
        track = Track(
            title="Song",
            artist="Artist",
            duration=180,
            url="https://my.mail.ru/music/search/song",
            source="Mail.ru Music",
            download_url="https://stream.my.mail.ru/audio.mp3",
        )
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl

        with tempfile.TemporaryDirectory() as directory:
            def create_mp3(urls):
                self.assertEqual(urls, ["https://stream.my.mail.ru/audio.mp3"])
                (Path(directory) / "track.mp3").touch()

            ydl.download.side_effect = create_mp3
            with patch("music_bot.music.yt_dlp.YoutubeDL", return_value=ydl):
                audio_path = download_track(track, directory)

        self.assertEqual(audio_path.name, "track.mp3")

    def test_mailru_result_uses_individual_track_page(self) -> None:
        ydl = MagicMock()
        extractor = MagicMock()
        track_id = "0123456789abcdef0123456789abcdef"
        extractor._search.return_value = {"MusicData": [{"File": track_id}]}
        extractor._extract_track.return_value = {
            "id": track_id,
            "track": "Song",
            "artist": "Artist",
            "duration": 180,
            "url": "//stream.my.mail.ru/audio.mp3",
        }

        with patch(
            "music_bot.music.MailRuMusicSearchIE",
            return_value=extractor,
        ):
            track = _search_mailru_track(ydl, "Song Artist")

        self.assertIsNotNone(track)
        assert track is not None
        self.assertEqual(
            track.url,
            f"https://my.mail.ru/music/songs/track-{track_id}",
        )
        self.assertEqual(track.download_url, "https://stream.my.mail.ru/audio.mp3")
        extractor._search.assert_called_once_with(
            "Song Artist",
            "https://my.mail.ru/music/search/Song%20Artist",
            "Song Artist",
            limit=1,
            offset=0,
        )


if __name__ == "__main__":
    unittest.main()
