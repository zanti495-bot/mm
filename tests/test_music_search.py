import unittest
from unittest.mock import MagicMock, patch

import yt_dlp

from music_bot.music import search_inline_audio, search_track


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

        with patch("music_bot.music.yt_dlp.YoutubeDL", return_value=ydl):
            track = search_track("Song Artist")

        self.assertEqual(track.url, "https://soundcloud.com/artist/song")
        self.assertEqual(
            [call.args[0] for call in ydl.extract_info.call_args_list],
            ["ytsearch1:Song Artist", "scsearch1:Song Artist"],
        )

    def test_inline_uses_next_source_when_first_has_no_mp3_stream(self) -> None:
        ydl = MagicMock()
        ydl.__enter__.return_value = ydl
        ydl.extract_info.side_effect = [
            {
                "entries": [
                    {
                        "title": "Song",
                        "artist": "Artist",
                        "duration": 180,
                        "webpage_url": "https://youtube.com/watch?v=song",
                    }
                ]
            },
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
            {
                "formats": [
                    {
                        "url": "https://cdn.youtube.com/audio",
                        "ext": "webm",
                        "vcodec": "none",
                        "acodec": "opus",
                    }
                ]
            },
            {
                "formats": [
                    {
                        "url": "https://cdn.soundcloud.com/audio.mp3",
                        "ext": "mp3",
                        "vcodec": "none",
                        "acodec": "mp3",
                        "abr": 192,
                    }
                ]
            },
        ]

        with patch("music_bot.music.yt_dlp.YoutubeDL", return_value=ydl):
            track, audio_url = search_inline_audio("Song Artist")

        self.assertEqual(track.source, "SoundCloud")
        self.assertEqual(audio_url, "https://cdn.soundcloud.com/audio.mp3")


if __name__ == "__main__":
    unittest.main()
