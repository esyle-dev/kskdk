"""Unit and integration tests for MP3ier search, catalog and download logic.

Run with: ./venv/bin/python -m unittest discover -s tests -v
No network access is required: providers and I/O are mocked.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import time
import types
import unittest
from pathlib import Path
from unittest import mock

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
    def test_yandex_registered_and_dydki_search_disabled(self):
        created = {}

        class FakeYandex:
            def __init__(self, token, proxies):
                created["yandex"] = (token, proxies)

        class FakeDydki:
            search_enabled = True

            def __init__(self):
                created["dydki"] = True

        def boom(*_a, **_k):
            raise RuntimeError("offline")

        with mock.patch.object(bot, "VK_ACCESS_TOKEN", ""), \
                mock.patch.object(bot, "YANDEX_MUSIC_TOKEN", "token"), \
                mock.patch.object(bot, "YANDEX_PROXIES", ["http://proxy:1"]), \
                mock.patch.object(bot, "AudiusClient", boom), \
                mock.patch.object(bot, "YandexMusicClient", FakeYandex), \
                mock.patch.object(bot, "DydkiClient", FakeDydki), \
                mock.patch.object(bot, "InternetArchiveClient", boom), \
                mock.patch.object(bot, "MusicBrainzClient", boom), \
                mock.patch.object(bot, "LastFmClient", boom), \
                mock.patch.object(bot, "DiscogsClient", boom):
            providers = bot._init_providers()
        self.assertIn("yandex", providers)
        self.assertIn("dydki", providers)
        self.assertIs(providers["dydki"].search_enabled, False)
        self.assertEqual(created["yandex"], ("token", ["http://proxy:1"]))


if __name__ == "__main__":
    unittest.main()
