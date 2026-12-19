"""Unit and integration tests for MP3ier search, catalog and download logic.

Run with: ./venv/bin/python -m unittest discover -s tests -v
No network access is required: providers and I/O are mocked.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import hmac
import io
import json
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock
from urllib.parse import urlencode

import bot


class ArtistMatchingTests(unittest.TestCase):
    def test_exact_case_insensitive(self):
        match = bot._match_artist("кино", [{"id": 1, "name": "КИНО"}])
        self.assertIsNotNone(match)
        self.assertEqual(match["artist"]["id"], 1)
        self.assertEqual(match["kind"], "exact")

    def test_cyrillic_to_latin_transliteration(self):
        match = bot._match_artist("Kino", [{"id": 7, "name": "Кино"}])
        self.assertIsNotNone(match)
        self.assertEqual(match["artist"]["id"], 7)
        self.assertEqual(match["kind"], "translit")

    def test_alias_and_extended_aliases(self):
        artist = {
            "id": 9,
            "name": "Кино",
            "aliases": ["Kino", "Кино (группа)"],
        }
        match = bot._match_artist("Kino", [artist])
        self.assertIsNotNone(match)
        self.assertEqual(match["kind"], "alias")
        self.assertEqual(match["matched_name"], "Kino")

    def test_fuzzy_typo_is_accepted_when_clear(self):
        match = bot._match_artist("Imagine Dragns", [{"id": 3, "name": "Imagine Dragons"}])
        self.assertIsNotNone(match)
        self.assertEqual(match["kind"], "fuzzy")
        self.assertEqual(match["artist"]["id"], 3)

    def test_fuzzy_ambiguity_rejected(self):
        # Both candidates have the same similarity ratio, so no safe choice.
        artists = [
            {"id": 1, "name": "abcdefghik"},
            {"id": 2, "name": "abcdefghil"},
        ]
        self.assertIsNone(bot._match_artist("abcdefghij", artists))

    def test_unrelated_artist_not_matched(self):
        self.assertIsNone(bot._match_artist("Queen", [{"id": 1, "name": "Кино"}]))

    def test_artist_track_collaboration_and_various_artists(self):
        self.assertTrue(bot._artist_matches_track("Кино feat. Виктор Цой", ["Кино"]))
        self.assertTrue(bot._artist_matches_track("Kino & Gruppa", ["Кино"]))
        self.assertFalse(bot._artist_matches_track("Various Artists", ["Кино"]))
        self.assertTrue(bot._is_various_artist("Various Artists"))
        self.assertTrue(bot._is_various_artist("VA"))
        self.assertFalse(bot._is_various_artist("Oliver Tree"))


class RankingAndMergeTests(unittest.TestCase):
    _prepare_candidate = staticmethod(bot._prepare_candidate)

    def _track(self, tid, title="Песня", artist="Кино", **extra):
        data = {
            "provider": "yandex",
            "id": tid,
            "title": title,
            "artist": artist,
            "duration_ms": 200_000,
            "playable": True,
        }
        data.update(extra)
        return data

    def test_marker_matches_whole_words(self):
        self.assertFalse(bot._marker_present("Oliver", ("live",)))
        self.assertTrue(bot._marker_present("Live at Wembley", ("live",)))
        self.assertTrue(bot._marker_present("Greatest Hits", ("greatest hits",)))

    def test_junk_filter_does_not_drop_dabro_or_meditation(self):
        dabro = self._track(
            1, "Юность", "Группа Dabro / Дабро",
            provider="youtube", id="aqsgyOhrRMY",
        )
        self.assertIsNotNone(bot._prepare_candidate(dabro, "dabro юность", 0))
        meditation = self._track(
            2, "Meditation", "Some Artist", provider="youtube", id="abcdefghijk",
        )
        self.assertIsNotNone(bot._prepare_candidate(meditation, "meditation", 0))
        karaoke = self._track(
            3, "Песня (Karaoke)", "Кино", provider="youtube", id="jklmnopqrst",
        )
        self.assertIsNone(bot._prepare_candidate(karaoke, "Кино песня", 0))

    def test_compilation_and_various_artists_suppressed(self):
        original = self._track(1, "Группа крови", "Кино", album="Группа крови")
        compilation = self._track(
            2, "Группа крови", "Кино", album="Greatest Hits",
        )
        va = self._track(3, "Группа крови", "Various Artists", album="Best of")
        score_original = bot._score_track(original, "Кино")
        self.assertGreater(score_original, bot._score_track(compilation, "Кино"))
        self.assertGreater(score_original, bot._score_track(va, "Кино"))

    def test_catalog_track_prioritized(self):
        general = self._prepare_candidate(self._track(10), "Кино", 0)
        catalog = self._prepare_candidate(
            self._track(11, _artist_catalog=True, _artist_id="1", _artist_catalog_rank=30),
            "Кино", 1,
        )
        merged = bot._merge_organism([general, catalog], "Кино", 10)
        self.assertEqual([t["id"] for t in merged], [11])
        merged_general_first = bot._merge_organism([catalog, general], "Кино", 10)
        self.assertEqual([t["id"] for t in merged_general_first], [11])

    def test_dedupe_by_track_id_and_identity(self):
        duplicate_id = self._track(42, album="A")
        duplicate_id_again = self._track(42, album="B", provider="yandex")
        duplicate_identity = self._track(43, provider="audius", album="A")
        merged = bot._merge_organism(
            [duplicate_id, duplicate_id_again, duplicate_identity], "Кино", 10,
        )
        self.assertEqual(len(merged), 1)
        # Catalog flag is preserved on merged representative.
        dup_catalog = self._prepare_candidate(
            self._track(42, _artist_catalog=True, _artist_id="7", _artist_catalog_rank=2),
            "Кино", 0,
        )
        merged_catalog = bot._merge_organism([duplicate_id, dup_catalog], "Кино", 10)
        self.assertTrue(merged_catalog[0].get("_artist_catalog"))
        self.assertEqual(merged_catalog[0].get("_artist_id"), "7")

    def test_live_suppressed_but_kept_in_results(self):
        studio = self._track(1, "Раньше", "Кино", album="Звезда по имени Солнце")
        live = self._track(2, "Раньше", "Кино", album="Live at Wembley")
        self.assertGreater(
            bot._score_track(studio, "Кино"), bot._score_track(live, "Кино"),
        )


class YandexCatalogTests(unittest.TestCase):
    def _client(self):
        client = bot.YandexMusicClient("dummy-token", [])
        return client

    def test_extract_nested_search_tracks_dedupes_and_uses_pager(self):
        payload = {
            "result": {
                "tracks": {
                    "results": [
                        {"id": 1, "title": "One"},
                        {"track": {"id": 2, "title": "Two"}},
                        {"id": 1, "title": "Duplicate"},
                    ],
                    "pager": {"total": 187},
                }
            }
        }
        rows, total, pager = bot.YandexMusicClient._extract_track_rows(payload)
        self.assertEqual([r["id"] for r in rows], [1, 2])
        self.assertEqual(total, 187)
        self.assertEqual(pager.get("total"), 187)

    def test_extract_artist_track_list(self):
        payload = {
            "result": {
                "tracks": [{"id": 5}, {"id": 6}],
                "pager": {"total": 2},
            }
        }
        rows, total, _ = bot.YandexMusicClient._extract_track_rows(payload)
        self.assertEqual([r["id"] for r in rows], [5, 6])
        self.assertEqual(total, 2)

    def test_catalog_paginates_all_pages_and_dedupes(self):
        client = self._client()
        page_size = 50
        total = 142
        all_tracks = [{"id": i, "title": f"Track {i}"} for i in range(1, total + 1)]
        calls = []

        def fake_request(path, params=None, **_kwargs):
            page = int((params or {}).get("page", 0))
            size = int((params or {}).get("page-size", page_size))
            calls.append(page)
            # Repeat one duplicate to verify ID-level dedupe across pages.
            chunk = all_tracks[page * size:(page + 1) * size]
            if page == 1 and chunk:
                chunk = chunk + [chunk[0]]
            return {
                "result": {
                    "tracks": chunk,
                    "pager": {"total": total},
                }
            }

        client._request = fake_request
        with mock.patch.object(bot, "YANDEX_CATALOG_PAGE_SIZE", page_size):
            catalog = client._fetch_artist_catalog("123", budget=5.0, max_pages=20)
        self.assertTrue(catalog["complete"])
        self.assertEqual(catalog["total"], total)
        self.assertEqual(catalog["fetched"], total)
        self.assertEqual(catalog["pages_expected"], 3)
        self.assertEqual(catalog["pages_loaded"], 3)
        self.assertEqual(len(catalog["tracks"]), total)
        self.assertEqual(len({t["id"] for t in catalog["tracks"]}), total)
        self.assertIsNone(catalog["limited_reason"])

    def test_catalog_page_cap_reports_incomplete(self):
        client = self._client()
        total = 6

        def fake_request(path, params=None, **_kwargs):
            page = int((params or {}).get("page", 0))
            size = int((params or {}).get("page-size", 2))
            start = page * size
            return {
                "result": {
                    "tracks": [{"id": i} for i in range(start + 1, min(start + size, total) + 1)],
                    "pager": {"total": total},
                }
            }

        client._request = fake_request
        with mock.patch.object(bot, "YANDEX_CATALOG_PAGE_SIZE", 2):
            catalog = client._fetch_artist_catalog("123", budget=5.0, max_pages=2)
        self.assertFalse(catalog["complete"])
        self.assertEqual(catalog["pages_expected"], 3)
        self.assertEqual(catalog["pages_requested"], 2)
        self.assertEqual(catalog["limited_reason"], "page_cap")
        self.assertEqual(catalog["fetched"], 4)

    def test_catalog_error_is_not_complete(self):
        client = self._client()

        def fake_request(path, params=None, **_kwargs):
            if int((params or {}).get("page", 0)) == 0:
                return {"result": {"tracks": [{"id": 1}], "pager": {"total": 4}}}
            raise bot.ProviderError("page failed")

        client._request = fake_request
        with mock.patch.object(bot, "YANDEX_CATALOG_PAGE_SIZE", 2):
            catalog = client._fetch_artist_catalog("123", budget=5.0, max_pages=4)
        self.assertFalse(catalog["complete"])
        self.assertEqual(catalog["limited_reason"], "partial_fetch")


class SearchPipelineTests(unittest.TestCase):
    def test_search_detailed_filters_noise_and_propagates_completeness(self):
        class FakeYandex:
            name = "yandex"
            search_enabled = True

            def search_detailed(self, query, limit):
                return {
                    "tracks": [
                        {
                            "provider": "yandex", "id": "101", "title": "Группа крови",
                            "artist": "Кино", "duration_ms": 200_000, "playable": True,
                            "_artist_catalog": True, "_artist_id": "77",
                            "_artist_catalog_rank": 0,
                        },
                        {
                            "provider": "yandex", "id": "102", "title": "Чужой шум",
                            "artist": "Other Artist", "duration_ms": 190_000, "playable": True,
                        },
                        {
                            "provider": "yandex", "id": "101", "title": "Группа крови",
                            "artist": "Кино", "duration_ms": 200_000, "playable": True,
                            "_artist_catalog": True, "_artist_id": "77",
                            "_artist_catalog_rank": 1,
                        },
                    ],
                    "meta": {
                        "kind": "artist",
                        "artist": {
                            "id": "77", "name": "Кино", "aliases": ["Kino"],
                            "matched_name": "Кино", "match": "exact",
                            "catalog_total": 142, "catalog_fetched": 50,
                            "catalog_returned": 1, "catalog_complete": False,
                            "limited_reason": "page_cap",
                            "pages_loaded": 1, "pages_expected": 3,
                            "pages_requested": 1,
                        },
                    },
                }

        class FakeOther:
            name = "audius"
            search_enabled = True

            def search(self, query, limit):
                return [
                    {
                        "provider": "audius", "id": "a1", "title": "Группа крови",
                        "artist": "Кино", "duration_ms": 201_000, "playable": True,
                    },
                    {
                        "provider": "audius", "id": "a2", "title": "Noise",
                        "artist": "Someone Else", "duration_ms": 120_000, "playable": True,
                    },
                ]

        class Disabled:
            name = "dydki"
            search_enabled = False

            def search(self, query, limit):
                raise AssertionError("disabled provider must not be searched")

        with mock.patch.object(bot, "PROVIDERS", {
            "yandex": FakeYandex(), "audius": FakeOther(), "dydki": Disabled(),
        }):
            result = asyncio.run(bot.search_all_detailed("Кино", 100))
        tracks = result["tracks"]
        meta = result["meta"]
        ids = [(t.get("provider"), t.get("id")) for t in tracks]
        self.assertNotIn(("yandex", "102"), ids)
        self.assertNotIn(("audius", "a2"), ids)
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(tracks), 1)
        # Catalog representative kept; dedupe by identity collapsed other copy.
        self.assertEqual(tracks[0]["provider"], "yandex")
        self.assertEqual(tracks[0]["id"], "101")
        self.assertTrue(meta["complete"] is False)
        self.assertEqual(meta["limited_reason"], "page_cap")
        self.assertEqual(meta["artist"]["catalog_total"], 142)
        self.assertEqual(meta["shown"], 1)

    def test_search_detailed_without_results_has_metadata(self):
        class EmptyProvider:
            name = "audius"
            search_enabled = True

            def search(self, query, limit):
                return []

        with mock.patch.object(bot, "PROVIDERS", {"audius": EmptyProvider()}):
            result = asyncio.run(bot.search_all_detailed("nothing", 20))
        self.assertEqual(result["tracks"], [])
        self.assertIn("meta", result)
        self.assertEqual(result["meta"]["kind"], "tracks")
        self.assertIs(result["meta"]["complete"], True)


class DownloaderTests(unittest.TestCase):
    def _track(self, **extra):
        data = {
            "provider": "vk",
            "id": "vk:1",
            "key": "vk:1",
            "title": "Группа крови",
            "artist": "Кино",
            "duration_ms": 200_000,
        }
        data.update(extra)
        return data

    def test_timeout_error_detection(self):
        self.assertTrue(bot._is_timeout_error(TimeoutError("x")))
        self.assertTrue(bot._is_timeout_error(asyncio.TimeoutError()))
        try:
            raise RuntimeError("wrapped") from TimeoutError("socket timed out")
        except RuntimeError as exc:
            self.assertTrue(bot._is_timeout_error(exc))
        self.assertFalse(bot._is_timeout_error(ValueError("bad data")))

    def test_valid_alt_requires_title_artist_duration(self):
        original = self._track()
        good = self._track(provider="dydki", id="d1", duration_ms=205_000)
        self.assertTrue(bot._valid_alt_track(original, good))
        self.assertFalse(bot._valid_alt_track(
            original, self._track(provider="dydki", id="d1", duration_ms=230_000),
        ))
        self.assertFalse(bot._valid_alt_track(
            original, self._track(provider="dydki", id="d1", duration_ms=0),
        ))
        self.assertFalse(bot._valid_alt_track(
            original, self._track(provider="dydki", id="d1", title="Другая песня"),
        ))
        self.assertFalse(bot._valid_alt_track(
            original, self._track(provider="dydki", id="d1", artist="Другой"),
        ))
        self.assertFalse(bot._valid_alt_track(
            self._track(provider="dydki", id="d1"),
            self._track(provider="dydki", id="d2"),
        ))
        self.assertFalse(bot._valid_alt_track(original, {
            "provider": "dydki", "title": original["title"], "artist": original["artist"],
            "duration_ms": 200_000,
        }))

    def test_timeout_skips_refresh_retry(self):
        calls = []

        def fake_download(track, dst, refresh=False):
            calls.append(refresh)
            raise TimeoutError("timed out")

        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "out.mp3"
            with mock.patch.object(bot, "_download_sync", side_effect=fake_download), \
                    mock.patch.object(bot, "_fast_alt_sync", return_value=None):
                with self.assertRaises(RuntimeError):
                    asyncio.run(bot.download_track(self._track(), dst))
        self.assertEqual(calls, [False])

    def test_invalid_fallback_not_downloaded(self):
        calls = []

        def fake_download(track, dst, refresh=False):
            calls.append((track.get("provider"), refresh))
            if track.get("provider") == "dydki":
                raise AssertionError("invalid fallback must not be downloaded")
            raise bot.ProviderError("cdn error")

        invalid_alt = self._track(provider="dydki", id="d1", duration_ms=180_000)
        # 180s vs 200s exceeds tolerance (10s) and is rejected.
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "out.mp3"
            with mock.patch.object(bot, "_download_sync", side_effect=fake_download), \
                    mock.patch.object(bot, "_fast_alt_sync", return_value=invalid_alt):
                with self.assertRaises(RuntimeError):
                    asyncio.run(bot.download_track(self._track(), dst))
        self.assertEqual(calls, [("vk", False), ("vk", True)])

    def test_valid_fallback_downloaded_after_selected_fails(self):
        calls = []

        def fake_download(track, dst, refresh=False):
            calls.append((track.get("provider"), refresh))
            if track.get("provider") == "dydki":
                dst.write_bytes(b"ID3" + b"0" * 4096)
                return
            raise bot.ProviderError("cdn error")

        valid_alt = {
            "provider": "dydki", "id": "d1", "key": "dydki:d1",
            "title": "Группа крови", "artist": "Кино", "duration_ms": 204_000,
            "download_url": "https://example.invalid/a.mp3",
        }
        with tempfile.TemporaryDirectory() as tmp:
            dst = Path(tmp) / "out.mp3"
            with mock.patch.object(bot, "_download_sync", side_effect=fake_download), \
                    mock.patch.object(bot, "_fast_alt_sync", return_value=valid_alt):
                asyncio.run(bot.download_track(self._track(), dst))
            self.assertTrue(dst.exists())
            self.assertGreater(dst.stat().st_size, 1024)
        self.assertEqual(calls, [("vk", False), ("vk", True), ("dydki", False)])

    def test_fast_alt_validates_candidate_and_caches_rejection(self):
        class FakeDydki:
            def __init__(self, alt):
                self.alt = alt
                self.calls = 0

            def get_track_for_row(self, _native, _row):
                self.calls += 1
                return self.alt

        original = self._track(title="Unique Song", artist="Кино", duration_ms=200_000)
        bad = self._track(
            provider="dydki", id="bad", title="Unique Song", artist="Кино",
            duration_ms=130_000,
        )
        fake = FakeDydki(bad)
        bot._FAST_ALT_CACHE.clear()
        with mock.patch.dict(bot.PROVIDERS, {"dydki": fake}, clear=False):
            self.assertIsNone(bot._fast_alt_sync(original))
            self.assertIsNone(bot._fast_alt_sync(original))
        # Second lookup uses the rejection cache, no repeated network work.
        self.assertEqual(fake.calls, 1)

        good = self._track(
            provider="dydki", id="good", title="Another Unique Song",
            artist="Кино", duration_ms=199_000,
        )
        original2 = self._track(title="Another Unique Song", artist="Кино")
        fake2 = FakeDydki(good)
        bot._FAST_ALT_CACHE.clear()
        with mock.patch.dict(bot.PROVIDERS, {"dydki": fake2}, clear=False):
            alt = bot._fast_alt_sync(original2)
        self.assertEqual(alt["id"], "good")


class PrepareCacheTests(unittest.TestCase):
    def test_web_prepare_reuses_stream_cache_without_download(self):
        from aiohttp import web

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "stream_cache"
            download_dir = root / "downloads"
            cache_dir.mkdir()
            download_dir.mkdir()
            cached = cache_dir / "55.mp3"
            cached.write_bytes(b"ID3" + b"x" * 4096)

            track = {
                "provider": "yandex", "id": "y1", "title": "Песня",
                "artist": "Кино", "duration_ms": 200_000,
            }
            row = {
                "id": 55, "title": "Песня", "artist": "Кино",
                "duration_ms": 200_000, "track_id": "yandex:y1",
                "file_id": "", "cover_file_id": "",
            }

            request = mock.Mock(spec=web.Request)
            request.json = mock.AsyncMock(return_value={"id": 55})

            with mock.patch.object(bot, "_session_user", return_value={"id": 1}), \
                    mock.patch.object(bot, "_rate_limited", return_value=False), \
                    mock.patch.object(bot, "PROVIDERS", {"yandex": object()}), \
                    mock.patch.object(bot, "track_row_by_id", return_value=row), \
                    mock.patch.object(bot, "fetch_track_obj", mock.AsyncMock(return_value=track)), \
                    mock.patch.object(bot, "download_track", mock.AsyncMock(
                        side_effect=AssertionError("must not download when cached"),
                    )), \
                    mock.patch.object(bot, "tag_mp3", lambda *a, **k: None), \
                    mock.patch.object(bot, "STREAM_CACHE_DIR", cache_dir), \
                    mock.patch.object(bot, "DOWNLOAD_DIR", download_dir), \
                    mock.patch.object(bot, "_download_filename", return_value="kino.mp3"):
                response = asyncio.run(bot.web_prepare(request))

            self.assertEqual(response.status, 200)
            data = json.loads(response.body.decode("utf-8"))
            self.assertTrue(data["url"].startswith("api/file/"))
            self.assertEqual(data["filename"], "kino.mp3")
            token = data["token"]
            produced = download_dir / f"{token}.mp3"
            self.assertTrue(produced.is_file())
            self.assertEqual(produced.read_bytes(), cached.read_bytes())
            self.assertIn(token, bot.DOWNLOAD_META)
            bot.DOWNLOAD_META.pop(token, None)


class ProviderInitTests(unittest.TestCase):
    def test_youtube_search_providers_registered_playback_only_ytdlp(self):
        created = {"search": 0}

        class FakeSearch:
            def __init__(self):
                self.search_enabled = True
                created["search"] += 1

        class FakeYouTube:
            def __init__(self):
                self.search_enabled = True

        with mock.patch.multiple(
            bot,
            YouTubeWebClient=FakeSearch,
            YTMusicClient=FakeSearch,
            NewPipeClient=FakeSearch,
            YouTubeJsClient=FakeSearch,
            VeromeClient=FakeSearch,
            InvidiousClient=FakeSearch,
            YouTubeClient=FakeYouTube,
        ):
            providers = bot._init_providers()

        self.assertEqual(
            set(providers),
            {"youtube_web", "ytmusic", "newpipe", "youtubejs", "verome", "invidious", "youtube"},
        )
        self.assertEqual(created["search"], 6)
        self.assertIs(providers["youtube"].search_enabled, False)
        for old_name in (
            "yandex", "vk", "audius", "dydki", "archive",
            "musicbrainz", "lastfm", "discogs",
        ):
            self.assertNotIn(old_name, providers)


class YouTubeSearchProviderTests(unittest.TestCase):
    def test_duration_seconds_and_normalized_track(self):
        self.assertEqual(bot._duration_seconds("2:10"), 130)
        self.assertEqual(bot._duration_seconds(154), 154)
        track = bot._youtube_normalize_track(
            "fh48h1gclVQ", title="Нефертити", artist="Ицык Цыпер",
            duration=130, thumbnail="https://i.ytimg.com/vi/fh48h1gclVQ/hqdefault.jpg",
            explicit_artist=True,
        )
        self.assertEqual(track["provider"], "youtube")
        self.assertEqual(track["key"], "youtube:fh48h1gclVQ")
        self.assertEqual(track["duration_ms"], 130000)
        self.assertTrue(track["playable"])
        self.assertEqual(track["ext"], "yt")
        self.assertIsNone(bot._youtube_normalize_track("bad-id", "x"))

    def test_ytmusic_client_parses_songs(self):
        client = bot.YTMusicClient()
        raw_song = {
            "videoId": "fh48h1gclVQ",
            "title": "Нефертити",
            "artists": [{"name": "Ицык Цыпер"}],
            "album": {"name": "Нефертити"},
            "duration_seconds": 130,
            "thumbnails": [{"url": "https://yt3.example/a.jpg", "width": 120}],
        }
        fake = types.SimpleNamespace(
            search=lambda query, filter=None, limit=None: [raw_song],
            get_search_suggestions=lambda query: ["нефертити", "нефертити ремикс"],
        )
        client._client = fake
        tracks = client.search("нефертити", 5)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["id"], "fh48h1gclVQ")
        self.assertEqual(tracks[0]["artist"], "Ицык Цыпер")
        self.assertEqual(tracks[0]["album"], "Нефертити")
        self.assertEqual(tracks[0]["duration_ms"], 130000)
        self.assertEqual(client.suggest("нефер", 5), ["нефертити", "нефертити ремикс"])

    def test_newpipe_and_youtubejs_parse_helper_items(self):
        item = [{
            "id": "fh48h1gclVQ",
            "title": "Нефертити",
            "uploader": "Ицык Цыпер",
            "duration": 130,
            "thumbnail": "https://i.ytimg.com/vi/fh48h1gclVQ/hqdefault.jpg",
        }]
        for cls in (bot.NewPipeClient, bot.YouTubeJsClient):
            client = cls()
            client.available = True
            with mock.patch.object(client, "_request", return_value=item):
                tracks = client.search("нефертити", 5)
            self.assertEqual(len(tracks), 1)
            self.assertEqual(tracks[0]["key"], "youtube:fh48h1gclVQ")
            self.assertEqual(tracks[0]["artist"], "Ицык Цыпер")
            self.assertEqual(tracks[0]["duration_ms"], 130000)
            client.stop()

    def test_verome_client_parses_response(self):
        class Resp:
            status_code = 200

            @staticmethod
            def json():
                return {
                    "results": [{
                        "videoId": "fh48h1gclVQ",
                        "title": "Нефертити",
                        "artists": [{"name": "Ицык Цыпер"}],
                        "duration": "2:10",
                        "thumbnails": [{"url": "https://yt3.example/a.jpg", "width": 100}],
                    }],
                }

        client = bot.VeromeClient("https://verome.example")
        with mock.patch.object(client.session, "get", return_value=Resp()):
            tracks = client.search("нефертити", 5)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["provider"], "youtube")
        self.assertEqual(tracks[0]["id"], "fh48h1gclVQ")
        self.assertEqual(tracks[0]["duration_ms"], 130000)

    def test_invidious_client_rotates_and_parses(self):
        class Resp:
            status_code = 200
            text = '[{"type":"video"}]'

            @staticmethod
            def json():
                return [{
                    "type": "video",
                    "videoId": "fh48h1gclVQ",
                    "title": "Нефертити",
                    "author": "Ицык Цыпер",
                    "lengthSeconds": 130,
                }]

        client = bot.InvidiousClient()
        client._instances_ts = time.monotonic()
        with mock.patch.object(client.session, "get", return_value=Resp()):
            tracks = client.search("нефертити", 5)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["key"], "youtube:fh48h1gclVQ")
        self.assertEqual(tracks[0]["artist"], "Ицык Цыпер")
        self.assertEqual(tracks[0]["duration_ms"], 130000)

    def test_youtube_web_client_parses_innertube_search(self):
        payload = {
            "contents": {
                "twoColumnSearchResultsRenderer": {
                    "primaryContents": {
                        "sectionListRenderer": {
                            "contents": [{
                                "itemSectionRenderer": {
                                    "contents": [
                                        {
                                            "videoRenderer": {
                                                "videoId": "fh48h1gclVQ",
                                                "title": {"runs": [{"text": "Ицык Цыпер - Нефертити"}]},
                                                "lengthText": {"simpleText": "2:10"},
                                                "ownerText": {"runs": [{"text": "Ицык Цыпер"}]},
                                                "thumbnail": {"thumbnails": [
                                                    {"url": "https://i.ytimg.com/vi/fh48h1gclVQ/hq.jpg", "width": 480},
                                                ]},
                                            },
                                        },
                                        {
                                            "videoRenderer": {
                                                "videoId": "fh48h1gclVQ",
                                                "title": {"simpleText": "дубль"},
                                            },
                                        },
                                    ],
                                },
                            }],
                        },
                    },
                },
            },
        }

        class Resp:
            status_code = 200

            @staticmethod
            def raise_for_status():
                return None

            @staticmethod
            def json():
                return payload

        client = bot.YouTubeWebClient()
        with mock.patch.object(client.session, "post", return_value=Resp()) as post:
            tracks = client.search("нефертити", 10)
        self.assertEqual(post.call_count, 1)
        self.assertEqual(len(tracks), 1)
        self.assertEqual(tracks[0]["provider"], "youtube")
        self.assertEqual(tracks[0]["key"], "youtube:fh48h1gclVQ")
        self.assertEqual(tracks[0]["duration_ms"], 130000)
        self.assertEqual(tracks[0]["artist"], "Ицык Цыпер")
        self.assertIn("Нефертити", tracks[0]["title"])

    def test_invidious_audio_rotates_itags_and_caches_final_url(self):
        class Resp:
            def __init__(self, status, headers=None, body=b"", url=""):
                self.status_code = status
                self.headers = headers or {}
                self._body = body
                self.url = url
                self.closed = False

            def close(self):
                self.closed = True

            def iter_content(self, chunk_size=65536):
                if self._body:
                    yield self._body

        client = bot.InvidiousClient()
        latest_calls = []
        stream_calls = []

        def fake_get(url, *args, **kwargs):
            if url.endswith("/latest_version"):
                itag = str((kwargs.get("params") or {}).get("itag"))
                latest_calls.append(itag)
                if itag == "140":
                    return Resp(302, {"Location": "https://comp.example/latest?id=x&itag=140"})
                return Resp(302, {"Location": "https://comp.example/latest?id=x&itag=251"})
            stream_calls.append((url, (kwargs.get("headers") or {}).get("Range")))
            if "itag=140" in url:
                return Resp(403, {"Content-Type": "text/html"}, url=url)
            if "comp.example/latest" in url:
                return Resp(206, {
                    "Content-Type": "audio/webm",
                    "Content-Range": "bytes 0-1023/2048",
                }, body=b"\x1a\x45\xdf\xa3" + b"x" * 64,
                    url="https://final.example/videoplayback?itag=251")
            return Resp(206, {
                "Content-Type": "audio/webm",
                "Content-Range": "bytes 1000-1023/2048",
            }, body=b"x" * 16, url=url)

        with mock.patch.object(client.session, "get", side_effect=fake_get):
            response = client.open_audio("fh48h1gclVQ", "bytes=0-1023")
            self.assertEqual(response.status_code, 206)
            self.assertEqual(response.headers["Content-Type"], "audio/webm")
            self.assertEqual(latest_calls, ["140", "251"])
            # Кэшируется финальный URL после редиректа companion-прокси.
            cached = client._audio_cache["fh48h1gclVQ"]
            self.assertEqual(cached["itag"], 251)
            self.assertEqual(cached["url"], "https://final.example/videoplayback?itag=251")
            # Второй Range-запрос идёт сразу по кэшированной ссылке.
            response2 = client.open_audio("fh48h1gclVQ", "bytes=1000-1023")
            self.assertEqual(response2.status_code, 206)
            self.assertEqual(latest_calls, ["140", "251"])
            self.assertEqual(
                stream_calls[-1][0], "https://final.example/videoplayback?itag=251",
            )
            self.assertEqual(stream_calls[-1][1], "bytes=1000-1023")

    def test_youtube_video_id_extraction(self):
        self.assertEqual(bot._youtube_video_id("fh48h1gclVQ"), "fh48h1gclVQ")
        self.assertEqual(
            bot._youtube_video_id("https://www.youtube.com/watch?v=fh48h1gclVQ&t=1"),
            "fh48h1gclVQ",
        )
        self.assertEqual(bot._youtube_video_id("youtube:fh48h1gclVQ"), "fh48h1gclVQ")
        self.assertEqual(bot._youtube_video_id("bad"), "")

    def test_wave_search_client_prefers_new_search_sources(self):
        fake = types.SimpleNamespace(search_enabled=True)
        playback = types.SimpleNamespace(search_enabled=False)
        with mock.patch.object(bot, "PROVIDERS", {
            "youtube": playback, "ytmusic": fake,
        }):
            self.assertIs(bot._wave_search_client(), fake)


class FakeWebRequest:
    """Лёгкий двойник aiohttp.Request для проверки web-обработчиков."""

    def __init__(self, body=None, query=None, match_info=None, headers=None, cookies=None):
        self._body = body if body is not None else {}
        self.query = query or {}
        self.match_info = match_info or {}
        self.headers = headers or {}
        self.cookies = cookies or {}
        self.url = types.SimpleNamespace(scheme="https")
        self.scheme = "https"
        self.host = self.headers.get("Host") or "airis-cm.ru"

    async def json(self):
        return self._body


class SearchSpeedTests(unittest.TestCase):
    def setUp(self):
        self._fail_patch = mock.patch.object(bot, "_SEARCH_PROVIDER_FAIL_UNTIL", {})
        self._fail_patch.start()

    def tearDown(self):
        self._fail_patch.stop()

    def test_returns_early_after_yandex_grace_when_enough_playable(self):
        class FastVk:
            name = "vk"
            search_enabled = True

            def search(self, query, limit):
                return [
                    {
                        "provider": "vk", "id": f"v{i}", "title": f"Track {i}",
                        "artist": "Artist", "duration_ms": 200_000, "playable": True,
                    }
                    for i in range(30)
                ]

        class SlowYandex:
            name = "yandex"
            search_enabled = True

            def search_detailed(self, query, limit):
                time.sleep(1.5)
                return {
                    "tracks": [{
                        "provider": "yandex", "id": "y1", "title": "Yandex Track",
                        "artist": "Artist", "duration_ms": 200_000, "playable": True,
                    }],
                    "meta": {"kind": "tracks", "artist": None},
                }

        with mock.patch.object(bot, "PROVIDERS", {"vk": FastVk(), "yandex": SlowYandex()}), \
                mock.patch.object(bot, "ORGANISM_SOFT_DEADLINE", 0.1), \
                mock.patch.object(bot, "ORGANISM_HARD_DEADLINE", 2.0), \
                mock.patch.object(bot, "YANDEX_EARLY_GRACE", 0.15):
            started = time.monotonic()
            result = asyncio.run(bot.search_all_detailed("speed test", 20))
            elapsed = time.monotonic() - started

        self.assertLess(elapsed, 1.1)
        self.assertGreaterEqual(len(result["tracks"]), 10)
        self.assertIn("yandex", result["meta"]["failed"])
        self.assertIn("yandex", result["meta"]["timed_out"])
        # Ранний выход не должен отправлять живой Yandex в cooldown.
        self.assertEqual(bot._provider_cooldown_remaining("yandex"), 0.0)

    def test_failed_provider_enters_cooldown_and_is_skipped(self):
        calls = {"bad": 0, "good": 0}

        class BadProvider:
            name = "bad"
            search_enabled = True

            def search(self, query, limit):
                calls["bad"] += 1
                raise RuntimeError("403 forbidden")

        class GoodProvider:
            name = "good"
            search_enabled = True

            def search(self, query, limit):
                calls["good"] += 1
                return [
                    {
                        "provider": "good", "id": f"g{i}", "title": f"Good {i}",
                        "artist": "Artist", "duration_ms": 180_000, "playable": True,
                    }
                    for i in range(12)
                ]

        with mock.patch.object(bot, "PROVIDERS", {
            "bad": BadProvider(), "good": GoodProvider(),
        }), mock.patch.object(bot, "SEARCH_PROVIDER_COOLDOWN", 30.0):
            first = asyncio.run(bot.search_all_detailed("first", 10))
            second = asyncio.run(bot.search_all_detailed("second", 10))

        self.assertEqual(calls["bad"], 1)
        self.assertEqual(calls["good"], 2)
        self.assertIn("bad", first["meta"]["failed"])
        self.assertIn("bad", second["meta"]["skipped"])
        self.assertGreater(bot._provider_cooldown_remaining("bad"), 0.0)

    def test_web_search_background_task_caches_after_client_cancel(self):
        calls = []

        async def slow_search(query, limit):
            calls.append((query, limit))
            await asyncio.sleep(0.2)
            return {
                "tracks": [{
                    "provider": "audius", "id": "a1", "title": "Background Song",
                    "artist": "Artist", "duration_ms": 120_000, "genre": "rock",
                    "playable": True,
                }],
                "meta": {"kind": "tracks", "artist": None, "complete": True},
            }

        def fake_ensure(tracks):
            return [
                {"id": i + 1, "title": t.get("title"), "artist": t.get("artist"),
                 "duration_ms": t.get("duration_ms") or 0}
                for i, t in enumerate(tracks)
            ]

        async def scenario():
            request = FakeWebRequest(query={"q": "Background Test"})
            task = asyncio.create_task(bot.web_search(request))
            await asyncio.sleep(0.03)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
            # Обработчик отменён, но фоновый расчёт должен дойти до кэша.
            await asyncio.sleep(0.32)
            cached = bot.WEB_SEARCH_CACHE.get("background test")
            self.assertIsNotNone(cached)
            self.assertEqual(cached[0]["results"][0]["title"], "Background Song")
            self.assertEqual(bot._WEB_SEARCH_INFLIGHT, {})
            again = await bot.web_search(FakeWebRequest(query={"q": "Background Test"}))
            self.assertEqual(again.status, 200)
            payload = json.loads(again.body.decode("utf-8"))
            self.assertEqual(payload["total"], 1)

        with mock.patch.object(bot, "WEB_SEARCH_CACHE", {}), \
                mock.patch.object(bot, "_WEB_SEARCH_INFLIGHT", {}), \
                mock.patch.object(bot, "_session_user", return_value={"id": 1}), \
                mock.patch.object(bot, "_rate_limited", return_value=False), \
                mock.patch.object(bot, "PROVIDERS", {"audius": object()}), \
                mock.patch.object(bot, "_search_all_shared_detailed", side_effect=slow_search), \
                mock.patch.object(bot, "ensure_tracks", side_effect=fake_ensure):
            asyncio.run(scenario())
        self.assertEqual(len(calls), 1)


class WaveTests(unittest.TestCase):
    def test_wave_genre_prioritizes_valid_slugs_for_compound_genres(self):
        client = bot.YandexMusicClient("token", [])
        seen = []
        valid = {"genre:hip-hop", "genre:rnb", "genre:electronic"}

        def fake_rotor(station, limit=10):
            seen.append(station)
            if station in valid:
                return [{
                    "provider": "yandex", "id": station, "title": "Wave",
                    "artist": "Artist", "duration_ms": 200_000, "playable": True,
                }]
            raise bot.ProviderError("bad genre")

        client._rotor = fake_rotor

        self.assertTrue(client.wave_genre("hip-hop/rap", 5))
        self.assertEqual(seen[0], "genre:hip-hop")

        seen.clear()
        self.assertTrue(client.wave_genre("r&b", 5))
        self.assertEqual(seen[0], "genre:rnb")

        seen.clear()
        self.assertTrue(client.wave_genre("electronic/dance", 5))
        self.assertEqual(seen[0], "genre:electronic")


class ProxyProbeSpeedTests(unittest.TestCase):
    def test_probe_returns_soon_after_enough_healthy_proxies(self):
        client = bot.YandexMusicClient(
            "token", ["http://p1", "http://p2", "http://p3"],
        )

        def fake_probe(proxy, timeout):
            if proxy == "http://p1":
                client._mark_ok(proxy, 0.01)
                return True
            time.sleep(0.9)
            return False

        started = time.monotonic()
        with mock.patch.object(client, "_probe_one", side_effect=fake_probe):
            client._probe_proxies()
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 0.75)
        self.assertTrue(client._state["http://p1"]["ok"])


class PlaylistTests(unittest.TestCase):
    def test_duplicate_playlist_names_are_allowed(self):
        stored = {"user": None}

        def get_user(uid):
            return stored["user"]

        def save_user(uid, name, username, avatar, seconds, likes, playlists, history):
            stored["user"] = {
                "id": uid, "name": name, "username": username, "avatar": avatar,
                "seconds": seconds, "likes": list(likes),
                "playlists": list(playlists), "history": list(history),
            }

        def request(name):
            return FakeWebRequest(body={"name": name})

        with mock.patch.object(bot, "_session_user", return_value={
            "id": 777, "first_name": "Tester", "username": "tester", "photo_url": "",
        }), mock.patch.object(bot, "_get_mp3ier_user", side_effect=get_user), \
                mock.patch.object(bot, "_save_mp3ier_user", side_effect=save_user):
            first = asyncio.run(bot.web_playlists(request("2021")))
            second = asyncio.run(bot.web_playlists(request("2021")))

        self.assertEqual(first.status, 200)
        self.assertEqual(second.status, 200)
        p1 = json.loads(first.body.decode("utf-8"))
        p2 = json.loads(second.body.decode("utf-8"))
        self.assertEqual(p1["name"], "2021")
        self.assertEqual(p2["name"], "2021")
        self.assertNotEqual(p1["id"], p2["id"])
        self.assertEqual([p["name"] for p in stored["user"]["playlists"]], ["2021", "2021"])


class AuthTests(unittest.TestCase):
    TOKEN = "123456:FAKE_TEST_TOKEN"

    def _init_data(self, token, user, auth_date):
        data = {
            "auth_date": str(auth_date),
            "query_id": "AAHdF6IQAAAAAN0XohDhrOrc",
            "user": json.dumps(user, ensure_ascii=False, separators=(",", ":")),
        }
        check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
        secret = hmac.new(b"WebAppData", token.encode(), hashlib.sha256).digest()
        data["hash"] = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
        return urlencode(data)

    def test_verify_webapp_init_data_valid_and_tampered(self):
        user = {"id": 7856557891, "first_name": "Egor", "username": "esyle"}
        raw = self._init_data(self.TOKEN, user, int(time.time()))
        with mock.patch.object(bot, "BOT_TOKEN", self.TOKEN):
            verified = bot._verify_webapp_init_data(raw)
            tampered = bot._verify_webapp_init_data(raw.replace("esyle", "hacker"))
        self.assertIsNotNone(verified)
        self.assertEqual(verified["id"], 7856557891)
        self.assertEqual(verified["username"], "esyle")
        self.assertIsNone(tampered)

    def test_deep_link_login_and_poll_creates_session(self):
        class FakeFrom:
            id = 7856557891
            first_name = "Egor"
            last_name = ""
            username = "esyle"

        class FakeMessage:
            def __init__(self):
                self.from_user = FakeFrom()
                self.answers = []

            async def answer(self, text, **kwargs):
                self.answers.append(text)

        codes = {}
        with mock.patch.object(bot, "WEB_LOGIN_CODES", codes), \
                mock.patch.object(bot, "_rate_limited", return_value=False), \
                mock.patch.object(bot, "BOT_USERNAME", "mp3ier_bot"), \
                mock.patch.object(bot, "ALLOWED_USERS", set()):
            start = asyncio.run(bot.web_auth_start(
                FakeWebRequest(headers={"Host": "airis-cm.ru"}),
            ))
            self.assertEqual(start.status, 200)
            start_data = json.loads(start.body.decode("utf-8"))
            code = start_data["code"]
            self.assertTrue(start_data["url"].startswith("https://t.me/mp3ier_bot?start=login_"))

            pending = asyncio.run(bot.web_auth_poll(
                FakeWebRequest(query={"code": code}),
            ))
            self.assertEqual(pending.status, 202)

            message = FakeMessage()
            asyncio.run(bot.cmd_start(
                message, types.SimpleNamespace(args="login_" + code),
            ))
            self.assertTrue(message.answers)
            self.assertIn("Вход подтверждён", message.answers[0])
            self.assertEqual(codes[code]["user"]["id"], 7856557891)

            poll_request = FakeWebRequest(query={"code": code})
            response = asyncio.run(bot.web_auth_poll(poll_request))
            self.assertEqual(response.status, 200)
            payload = json.loads(response.body.decode("utf-8"))
            self.assertEqual(payload["user"]["id"], 7856557891)
            cookie = response.cookies[bot.WEBAPP_SESSION_COOKIE].value
            session_request = FakeWebRequest(cookies={bot.WEBAPP_SESSION_COOKIE: cookie})
            session = bot._session_user(session_request)
            self.assertEqual(session["id"], 7856557891)

            stale = asyncio.run(bot.web_auth_poll(
                FakeWebRequest(query={"code": code}),
            ))
            self.assertEqual(stale.status, 404)


class PlaylistCoverTests(unittest.TestCase):
    def test_cover_upload_sanitizes_and_saves_webp(self):
        from PIL import Image

        img = io.BytesIO()
        Image.new("RGB", (256, 256), (20, 40, 60)).save(img, format="PNG")
        raw = img.getvalue()

        class Part:
            def __init__(self, name, value, headers=None):
                self.name = name
                self.value = value
                self.headers = headers or {}

            async def text(self):
                return self.value

            async def read_chunk(self, size=65536):
                if not isinstance(self.value, bytes) or not self.value:
                    return b""
                chunk = self.value[:size]
                self.value = self.value[size:]
                return chunk

        class Multipart:
            def __init__(self, parts):
                self._parts = list(parts)

            async def next(self):
                return self._parts.pop(0) if self._parts else None

        class CoverRequest:
            async def multipart(self):
                return Multipart([
                    Part("playlist", "p1"),
                    Part("file", raw, {"Content-Type": "image/png"}),
                ])

        saved = {}

        def save_user(uid, name, username, avatar, seconds, likes, playlists, history):
            saved["playlists"] = playlists

        user = {
            "id": 123, "name": "Test", "username": "", "avatar": "",
            "seconds": 0, "likes": [], "history": [],
            "playlists": [{"id": "p1", "name": "2021", "tracks": [], "cover": ""}],
        }
        with tempfile.TemporaryDirectory() as tmp:
            covers = Path(tmp) / "covers"
            with mock.patch.object(bot, "_session_user", return_value={"id": 123}), \
                    mock.patch.object(bot, "_rate_limited", return_value=False), \
                    mock.patch.object(bot, "_get_mp3ier_user", return_value=user), \
                    mock.patch.object(bot, "_save_mp3ier_user", side_effect=save_user), \
                    mock.patch.object(bot, "PLAYLIST_COVER_DIR", covers):
                response = asyncio.run(bot.web_playlist_cover_upload(CoverRequest()))
        self.assertEqual(response.status, 200)
        data = json.loads(response.body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertTrue(data["cover"].startswith("api/playlist-cover/123/"))
        self.assertTrue(data["cover"].endswith(".webp"))
        self.assertTrue(saved["playlists"][0]["cover"].endswith(".webp"))


class StreamAndShareTests(unittest.TestCase):
    def test_parse_range_variants(self):
        self.assertEqual(bot._parse_range("bytes=0-99", 1000), (0, 99))
        self.assertEqual(bot._parse_range("bytes=100-", 1000), (100, 999))
        self.assertEqual(bot._parse_range("bytes=-50", 1000), (950, 999))
        self.assertIsNone(bot._parse_range("bytes=1000-", 1000))
        self.assertIsNone(bot._parse_range("items=0-1", 1000))

    def test_stream_cache_ready_and_store_threshold(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            with mock.patch.object(bot, "STREAM_CACHE_DIR", cache_dir):
                self.assertIsNone(bot._stream_cache_if_ready(5))
                small = cache_dir / "5.src"
                small.write_bytes(b"x" * 500)
                bot._store_stream_cache(small, 5)
                self.assertFalse((cache_dir / "5.mp3").exists())
                full = cache_dir / "6.src"
                full.write_bytes(b"ID3" + b"x" * 4096)
                bot._store_stream_cache(full, 6)
                ready = bot._stream_cache_if_ready(6)
                self.assertEqual(ready, cache_dir / "6.mp3")
                self.assertEqual(ready.read_bytes(), full.read_bytes())

    def test_stream_cache_hit_returns_file_without_provider(self):
        with tempfile.TemporaryDirectory() as tmp:
            cache_dir = Path(tmp)
            cached = cache_dir / "55.mp3"
            cached.write_bytes(b"ID3" + b"a" * 4096)
            request = FakeWebRequest(match_info={"id": "55"})
            with mock.patch.object(bot, "_session_user", return_value={"id": 1}), \
                    mock.patch.object(bot, "track_row_by_id", return_value={
                        "id": 55, "track_id": "yandex:y1", "title": "Song",
                        "artist": "Artist", "duration_ms": 200_000,
                    }), mock.patch.object(bot, "STREAM_CACHE_DIR", cache_dir), \
                    mock.patch.object(bot, "PROVIDERS", {}), \
                    mock.patch.object(bot, "fetch_track_obj", mock.AsyncMock(
                        side_effect=AssertionError("cache hit must not fetch track"),
                    )):
                response = asyncio.run(bot.web_stream(request))
        from aiohttp import web
        self.assertIsInstance(response, web.FileResponse)
        self.assertEqual(response.status, 200)
        self.assertEqual(response.headers["Content-Type"], "audio/mpeg")
        self.assertEqual(response.headers["Accept-Ranges"], "bytes")
        self.assertIn("max-age=86400", response.headers["Cache-Control"])

    def test_public_file_url_prefers_webapp_url_and_forwarded_prefix(self):
        request = FakeWebRequest(headers={
            "X-Forwarded-Proto": "https",
            "X-Forwarded-Host": "airis-cm.ru",
            "X-Original-URI": "/music/api/share",
        })
        with mock.patch.object(bot, "WEBAPP_URL", "https://airis-cm.ru/music"):
            self.assertEqual(
                bot._public_file_url(request, "tok"),
                "https://airis-cm.ru/music/api/pub/tok",
            )
        with mock.patch.object(bot, "WEBAPP_URL", ""):
            self.assertEqual(
                bot._public_file_url(request, "tok"),
                "https://airis-cm.ru/music/api/pub/tok",
            )

    def test_share_reuses_stream_cache_and_prepares_inline_message(self):
        class FakeBot:
            def __init__(self):
                self.prepared = None

            async def save_prepared_inline_message(self, **kwargs):
                self.prepared = kwargs
                return types.SimpleNamespace(id="share-ok")

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "stream_cache"
            download_dir = root / "downloads"
            cache_dir.mkdir()
            download_dir.mkdir()
            cached = cache_dir / "77.mp3"
            cached.write_bytes(b"ID3" + b"z" * 4096)
            row = {
                "id": 77, "title": "Песня", "artist": "Кино",
                "duration_ms": 200_000, "track_id": "yandex:y1",
            }
            track = {
                "provider": "yandex", "id": "y1", "title": "Песня",
                "artist": "Кино", "duration_ms": 200_000,
            }
            bot_stub = FakeBot()
            request = FakeWebRequest(
                body={"id": 77},
                headers={
                    "X-Forwarded-Proto": "https",
                    "X-Forwarded-Host": "airis-cm.ru",
                    "X-Original-URI": "/music/api/share",
                },
            )
            download_meta = {}
            with mock.patch.object(bot, "_session_user", return_value={"id": 123}), \
                    mock.patch.object(bot, "_rate_limited", return_value=False), \
                    mock.patch.object(bot, "PROVIDERS", {"yandex": object()}), \
                    mock.patch.object(bot, "WEBAPP_URL", ""), \
                    mock.patch.object(bot, "STREAM_CACHE_DIR", cache_dir), \
                    mock.patch.object(bot, "DOWNLOAD_DIR", download_dir), \
                    mock.patch.object(bot, "DOWNLOAD_META", download_meta), \
                    mock.patch.object(bot, "track_row_by_id", return_value=row), \
                    mock.patch.object(bot, "fetch_track_obj", mock.AsyncMock(return_value=track)), \
                    mock.patch.object(bot, "download_track", mock.AsyncMock(
                        side_effect=AssertionError("share must reuse stream cache"),
                    )), mock.patch.object(bot, "tag_mp3", lambda *a, **k: None), \
                    mock.patch.object(bot, "_download_filename", return_value="kino.mp3"), \
                    mock.patch.object(bot, "_display_title", return_value="Кино"), \
                    mock.patch.object(bot, "inline_thumbnail_url", return_value=None), \
                    mock.patch.object(bot, "_BOT", bot_stub):
                response = asyncio.run(bot.web_share(request))
            self.assertEqual(response.status, 200)
            data = json.loads(response.body.decode("utf-8"))
            self.assertEqual(data, {"mode": "share", "share_id": "share-ok"})
            prepared = bot_stub.prepared
            self.assertIsNotNone(prepared)
            self.assertTrue(prepared["allow_user_chats"])
            self.assertTrue(prepared["allow_bot_chats"])
            self.assertIn("https://airis-cm.ru/music/api/pub/", prepared["result"].audio_url)
            token = prepared["result"].audio_url.rsplit("/", 1)[-1]
            self.assertTrue((download_dir / f"{token}.mp3").is_file())
            self.assertIn(token, download_meta)
            self.assertGreater(download_meta[token]["expires"], time.time() + 86400)

    def test_share_direct_sends_audio_and_caches_file_id(self):
        class FakeBot:
            def __init__(self):
                self.sent = None

            async def send_audio(self, **kwargs):
                self.sent = kwargs
                return types.SimpleNamespace(audio=types.SimpleNamespace(file_id="file123"))

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            cache_dir = root / "stream_cache"
            download_dir = root / "downloads"
            cache_dir.mkdir()
            download_dir.mkdir()
            row = {
                "id": 88, "title": "Трек", "artist": "Артист",
                "duration_ms": 180_000, "track_id": "vk:1_2",
            }
            track = {
                "provider": "vk", "id": "1_2", "title": "Трек",
                "artist": "Артист", "duration_ms": 180_000,
            }
            bot_stub = FakeBot()
            set_file_id = mock.Mock()

            def fake_download(_track, dst):
                dst.write_bytes(b"ID3" + b"m" * 4096)

            with mock.patch.object(bot, "_session_user", return_value={"id": 123}), \
                    mock.patch.object(bot, "_rate_limited", return_value=False), \
                    mock.patch.object(bot, "PROVIDERS", {"vk": object()}), \
                    mock.patch.object(bot, "STREAM_CACHE_DIR", cache_dir), \
                    mock.patch.object(bot, "DOWNLOAD_DIR", download_dir), \
                    mock.patch.object(bot, "DOWNLOAD_META", {}), \
                    mock.patch.object(bot, "track_row_by_id", return_value=row), \
                    mock.patch.object(bot, "fetch_track_obj", mock.AsyncMock(return_value=track)), \
                    mock.patch.object(bot, "download_track", side_effect=fake_download), \
                    mock.patch.object(bot, "tag_mp3", lambda *a, **k: None), \
                    mock.patch.object(bot, "_download_filename", return_value="track.mp3"), \
                    mock.patch.object(bot, "_display_title", return_value="Трек"), \
                    mock.patch.object(bot, "get_thumbnail", mock.AsyncMock(return_value=None)), \
                    mock.patch.object(bot, "audio_caption", lambda *a, **k: "caption"), \
                    mock.patch.object(bot, "set_file_id", set_file_id), \
                    mock.patch.object(bot, "_BOT", bot_stub):
                response = asyncio.run(bot.web_share(
                    FakeWebRequest(body={"id": 88, "direct": True}),
                ))
            self.assertEqual(response.status, 200)
            data = json.loads(response.body.decode("utf-8"))
            self.assertEqual(data, {"mode": "message"})
            self.assertIsNotNone(bot_stub.sent)
            self.assertEqual(bot_stub.sent["chat_id"], 123)
            self.assertEqual(bot_stub.sent["title"], "Трек")
            set_file_id.assert_called_once_with(88, "file123")
            self.assertTrue((cache_dir / "88.mp3").is_file())


class HealthEndpointTests(unittest.TestCase):
    def test_health_reports_active_search_sources_not_ytdlp_only(self):
        fake_provider = types.SimpleNamespace(search_enabled=True)
        disabled_provider = types.SimpleNamespace(search_enabled=False)
        with mock.patch.object(bot, "PROVIDERS", {
            "audius": fake_provider, "dydki": disabled_provider,
        }), mock.patch.object(bot.shutil, "which", return_value=None):
            response = asyncio.run(bot.web_yt_health(FakeWebRequest()))
        self.assertEqual(response.status, 200)
        data = json.loads(response.body.decode("utf-8"))
        self.assertTrue(data["ok"])
        self.assertEqual(data["providers"], ["audius"])
        self.assertFalse(data["ytdlp_ok"])


class FrontendAssetTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.root = Path(bot.__file__).resolve().parent / "webapp"
        cls.html = (cls.root / "index.html").read_text(encoding="utf-8")
        cls.js = (cls.root / "app.js").read_text(encoding="utf-8")
        cls.css = (cls.root / "style.css").read_text(encoding="utf-8")

    def test_hero_uses_bot_logo_3d_and_correct_drag_physics(self):
        self.assertIn("assets/bot-logo.png", self.html)
        self.assertIn("bot3d-coin", self.html)
        self.assertNotIn("crystal", self.html.lower())
        self.assertNotIn("setupCrystalControl", self.js)
        self.assertIn("function setupHero3d()", self.js)
        self.assertIn("rotX = Math.max(-1.15, Math.min(1.15, rotX - dy * 0.012))", self.js)
        self.assertIn("rotY += spinSpeed() * dt", self.js)
        self.assertIn("// Автовращение запускается сразу после отпускания", self.js)
        self.assertTrue((self.root / "assets" / "bot-logo.png").is_file())

    def test_settings_reworked_with_symbolic_theme_and_customization(self):
        self.assertIn('data-theme-choice="light"', self.html)
        self.assertIn('data-theme-choice="dark"', self.html)
        for group in ("accent", "font", "radius", "heroSpin"):
            self.assertIn(f'data-choice="{group}"', self.html)
        self.assertNotIn("Профиль и статистика", self.html)
        self.assertNotIn("Бот MP3ier", self.html)
        self.assertNotIn("Версия 8", self.html)
        self.assertNotIn("Версия 8", self.js)
        self.assertIn("Версия 9", self.html)
        self.assertIn("Версия 9", self.js)
        self.assertIn('data-setting="prefetch"', self.html)
        for token in ("data-accent=", "data-font=", "data-radius="):
            self.assertIn(token, self.css)

    def test_search_abort_cover_compression_and_youtube_sources(self):
        self.assertNotIn("'Запрос отменён'", self.js)
        self.assertIn("if (err && err.name === 'AbortError') return;", self.js)
        self.assertIn("if (controller !== state.searchController || controller.signal.aborted) return;", self.js)
        self.assertIn("function compressCoverImage(file)", self.js)
        self.assertIn("canvas.toBlob", self.js)
        self.assertIn("response.status === 413", self.js)
        self.assertIn("Загружаем обложку…", self.js)
        for label in (
            "YouTube API", "ytmusicapi", "NewPipe Extractor", "YouTube.js",
            "Verome API", "Invidious",
        ):
            self.assertIn(label, self.html)
        self.assertNotIn("Yandex Music", self.html)
        for key in ("youtube_web", "ytmusic", "newpipe", "youtubejs", "verome", "invidious"):
            self.assertIn(key, self.js)

    def test_playback_cache_repeat_prefetch_login_and_share(self):
        self.assertIn("AUDIO_CACHE_MAX = 8", self.js)
        self.assertIn("audioCache", self.js)
        self.assertIn("function prefetchAround()", self.js)
        self.assertIn("repeatMode === 'one'", self.js)
        self.assertIn("if (repeatMode === 'all')", self.js)
        self.assertIn("cycleRepeatMode", self.js)
        self.assertIn("tg.shareMessage", self.js)
        self.assertIn("direct: true", self.js)
        self.assertIn("api('api/auth/poll?code='", self.js)
        self.assertIn("setInterval(tick, 1000)", self.js)
        self.assertIn("Открыть Telegram", self.js)
        self.assertIn("state.playlistBusy", self.js)

    def test_gzip_assets_match_sources(self):
        for name in ("app.js", "index.html", "style.css"):
            source = (self.root / name).read_bytes()
            gz_path = self.root / (name + ".gz")
            self.assertTrue(gz_path.is_file(), f"missing {gz_path}")
            self.assertEqual(
                gzip.decompress(gz_path.read_bytes()), source,
                f"stale gzip artifact: {gz_path}",
            )


if __name__ == "__main__":
    unittest.main()
