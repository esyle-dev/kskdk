"""MP3ier: Telegram-бот и Mini App для поиска и прослушивания музыки.

Единственный источник — Yandex Music через OAuth-токен и пул RU-прокси.
Поиск, «Моя волна», стриминг и скачивание идут через один клиент
`YandexMusicClient`; при сбое прокси автоматически переключается на следующий.

Все HTTP-клиенты синхронные (`requests`), поэтому сетевые вызовы уходят в
`asyncio.to_thread`, чтобы не блокировать event loop aiogram.

Инлайн-режим: @mp3ier_bot {запрос} — список треков; нажатие:
  • трек уже отправлялся ботом (есть file_id) → аудио прилетает мгновенно;
  • новый трек → карточка с диплинком «🎧 Найти трек по названию»
    (https://t.me/<bot>?start=t<ID>) — по клику бот в ЛС качает и присылает MP3,
    file_id кэшируется, дальше в инлайне этот трек уже отдаётся сразу файлом.
"""

import atexit
import ast
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor, as_completed, wait, FIRST_COMPLETED
import difflib
import hashlib
import hmac
import html
import io
import json
import logging
import os
import queue
import re
import secrets
import shutil
import signal
import sqlite3
import subprocess
import tempfile
import threading
import time
import unicodedata
import xml.etree.ElementTree as ET
from collections import deque
from pathlib import Path
from urllib.parse import parse_qsl, quote, urljoin

import requests
from aiohttp import web

try:
    from PIL import Image, UnidentifiedImageError
except Exception:  # Pillow необязателен для остальной части сервиса
    Image = None

    class UnidentifiedImageError(Exception):
        pass

from aiogram import Bot, Dispatcher, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ChatAction
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    CallbackQuery,
    FSInputFile,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultAudio,
    InlineQueryResultCachedAudio,
    InputTextMessageContent,
    MenuButtonWebApp,
    Message,
    WebAppInfo,
)

# ====================== КОНФИГ ======================

def _proxy_list(raw: str) -> list[str]:
    out: list[str] = []
    for part in re.split(r"[\s,;]+", raw or ""):
        part = part.strip()
        if not part:
            continue
        if "://" not in part:
            part = "http://" + part
        if part.startswith(("http://", "https://")):
            out.append(part)
    return list(dict.fromkeys(out))


BOT_TOKEN = os.getenv("BOT_TOKEN", "")
AUDIUS_API_KEY = os.getenv("AUDIUS_API_KEY", "")
AUDIUS_BEARER = os.getenv("AUDIUS_API_BEARER", "")
AUDIUS_BASE_URL = os.getenv("AUDIUS_BASE_URL", "https://api.audius.co/v1")

JAMENDO_CLIENT_ID = os.getenv("JAMENDO_CLIENT_ID", "")
JAMENDO_BASE_URL = os.getenv("JAMENDO_BASE_URL", "https://api.jamendo.com/v3.0")

FREETOUSE_BASE_URL = os.getenv("FREETOUSE_BASE_URL", "https://api.freetouse.com/v3")

# Бесплатные каталоги без ключей (полные треки + обложки).
JIOSAAVN_BASE_URL = os.getenv("JIOSAAVN_BASE_URL", "https://www.jiosaavn.com/api.php")
KUWO_SEARCH_URL = os.getenv("KUWO_SEARCH_URL", "https://search.kuwo.cn/r.s")
KUWO_STREAM_URL = os.getenv("KUWO_STREAM_URL", "https://antiserver.kuwo.cn/anti.s")
OPENVERSE_BASE_URL = os.getenv("OPENVERSE_BASE_URL", "https://api.openverse.org/v1")
CCMIXTER_BASE_URL = os.getenv("CCMIXTER_BASE_URL", "https://ccmixter.org/api/query")
INTERNET_ARCHIVE_BASE_URL = os.getenv("INTERNET_ARCHIVE_BASE_URL", "https://archive.org")
COMMONS_API_URL = os.getenv("COMMONS_API_URL", "https://commons.wikimedia.org/w/api.php")
DYDKI_BASE_URL = os.getenv("DYDKI_BASE_URL", "https://dydki.net/").rstrip("/")
DYDKI_READER_URL = os.getenv("DYDKI_READER_URL", "https://r.jina.ai/http://dydki.net/")

# Метаданные: MusicBrainz (без ключа), Last.fm (ключ), Discogs (токен).
MUSICBRAINZ_BASE_URL = os.getenv("MUSICBRAINZ_BASE_URL", "https://musicbrainz.org/ws/2")
MUSICBRAINZ_USER_AGENT = os.getenv(
    "MUSICBRAINZ_USER_AGENT", "MP3ier/1.0 ( https://airis-cm.ru/music/ )",
)
LASTFM_API_KEY = os.getenv("LASTFM_API_KEY", "")
LASTFM_BASE_URL = os.getenv("LASTFM_BASE_URL", "https://ws.audioscrobbler.com/2.0")
DISCOGS_TOKEN = os.getenv("DISCOGS_TOKEN", "") or os.getenv("DISCOGS_API_KEY", "")
DISCOGS_BASE_URL = os.getenv("DISCOGS_BASE_URL", "https://api.discogs.com")

# Поисковый «организм»: мягкий/жёсткий дедлайны (сек).
ORGANISM_SOFT_DEADLINE = float(os.getenv("ORGANISM_SOFT_DEADLINE", "1.5"))
ORGANISM_HARD_DEADLINE = float(os.getenv("ORGANISM_HARD_DEADLINE", "5.5"))
YANDEX_EARLY_GRACE = float(os.getenv("YANDEX_EARLY_GRACE", "1.0"))

# Yandex Music: OAuth-токен + пул российских HTTP(S)-прокси. API отвечает 451
# с не-RU адресов, поэтому все запросы идут через прокси с фейловером.
YANDEX_MUSIC_TOKEN = os.getenv("YANDEX_MUSIC_TOKEN", "")
YANDEX_PROXIES = _proxy_list(os.getenv("YANDEX_PROXIES", ""))
YANDEX_MUSIC_CLIENT = os.getenv("YANDEX_MUSIC_CLIENT", "YandexMusicAndroid/24023621")
YANDEX_API_TIMEOUT = float(os.getenv("YANDEX_API_TIMEOUT", "8"))
YANDEX_CONNECT_TIMEOUT = float(os.getenv("YANDEX_CONNECT_TIMEOUT", "2.5"))
YANDEX_PROXY_PROBE_TIMEOUT = float(os.getenv("YANDEX_PROXY_PROBE_TIMEOUT", "2.5"))
YANDEX_PROBE_TTL = float(os.getenv("YANDEX_PROBE_TTL", "120"))
YANDEX_PROXY_COOLDOWN = int(os.getenv("YANDEX_PROXY_COOLDOWN", "90"))
YANDEX_MAX_ATTEMPTS = max(1, int(os.getenv("YANDEX_MAX_ATTEMPTS", "4")))
YANDEX_CATALOG_PAGE_SIZE = max(10, min(100, int(os.getenv("YANDEX_CATALOG_PAGE_SIZE", "50"))))
YANDEX_CATALOG_MAX_PAGES = max(1, int(os.getenv("YANDEX_CATALOG_MAX_PAGES", "20")))
YANDEX_CATALOG_BUDGET = float(os.getenv("YANDEX_CATALOG_BUDGET", "4.0"))
WEB_SEARCH_HARD_DEADLINE = float(os.getenv("WEB_SEARCH_HARD_DEADLINE", "6.0"))

# VK: неофициальный audio API. Без токена провайдер отключён.
VK_ACCESS_TOKEN = os.getenv("VK_ACCESS_TOKEN", "")
VK_USER_AGENT = os.getenv(
    "VK_USER_AGENT",
    "VKAndroidApp/4.13.1-1206 (Android 4.4.3; SDK 19; armeabi; ; ru)",
)
VK_API_VERSION = os.getenv("VK_API_VERSION", "5.95")
VK_BASE_URL = os.getenv("VK_BASE_URL", "https://api.vk.com/method")

# YouTube через yt-dlp: полные треки мейнстрима без ключей (нужен бинарь yt-dlp + ffmpeg).
YTDLP_BIN = os.getenv("YTDLP_BIN", "yt-dlp")
YOUTUBE_ENABLED = os.getenv("YOUTUBE_ENABLED", "1") not in ("0", "false", "no", "")

DB_PATH = os.getenv("MUSIC_DB", os.getenv("AUDIUS_DB", os.getenv("YM_DB", "/root/ymusic_bot/tracks.db")))
BASE_DIR = Path(__file__).resolve().parent

# Mini App
WEBAPP_DIR = BASE_DIR / "webapp"
PLAYLIST_COVER_DIR = BASE_DIR / "playlist_covers"
PLAYLIST_COVER_MAX_BYTES = 8 * 1024 * 1024
PLAYLIST_COVER_MAX_PIXELS = 16_000_000
WEBAPP_HOST = os.getenv("WEBAPP_HOST", "127.0.0.1")
WEBAPP_PORT = int(os.getenv("WEBAPP_PORT", "8091"))
WEBAPP_URL = os.getenv("WEBAPP_URL", "").strip()
DOWNLOAD_DIR = Path(
    os.getenv("AUDIUS_DOWNLOAD_DIR", os.getenv("YM_DOWNLOAD_DIR", str(BASE_DIR / "tmp_downloads")))
)
DOWNLOAD_TTL = int(os.getenv("AUDIUS_DOWNLOAD_TTL", os.getenv("YM_DOWNLOAD_TTL", "300")))
SHARE_TTL = int(os.getenv("YM_SHARE_TTL", "604800"))
STREAM_CACHE_DIR = Path(os.getenv("YM_STREAM_CACHE_DIR", str(BASE_DIR / "stream_cache")))
STREAM_CACHE_TTL = int(os.getenv("YM_STREAM_CACHE_TTL", "604800"))
_YT_DIRECT_CACHE: dict[str, tuple[str, float]] = {}
_YT_DIRECT_TTL = int(os.getenv("YM_YT_DIRECT_TTL", "3600"))
WEB_RESULTS_LIMIT = int(os.getenv("AUDIUS_WEB_RESULTS", os.getenv("YM_WEB_RESULTS", "1000")))
WEBAPP_SESSION_SECRET = os.getenv("WEBAPP_SESSION_SECRET", "").strip()
WEBAPP_SESSION_COOKIE = "ymusic_session"
WEBAPP_SESSION_TTL = 30 * 24 * 60 * 60
WEB_LOGIN_CODES: dict[str, dict] = {}
WEB_LOGIN_CODE_TTL = 5 * 60
WEB_AVATAR_CACHE: dict[int, tuple[bytes, str, float]] = {}
WEB_AVATAR_TTL = 6 * 60 * 60
_LISTEN_RECENT: dict[tuple[int, str], float] = {}

# Пусто -> бот открыт для всех. Иначе — только перечисленные telegram id.
ALLOWED_USERS = {
    int(x) for x in re.split(r"[,\s]+", os.getenv("ALLOWED_USERS", "")) if x.strip().isdigit()
}
HUMY_ADMIN_ID = int(os.getenv("TELEGRAM_ADMIN_USER_ID", "7856557891"))

RESULTS_LIMIT = 10
INLINE_LIMIT = 10
BOT_API_MAX = 50 * 1024 * 1024
CACHE_TTL = 30 * 60

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("ymusic_bot")

_EMOJI_DEFAULT = {
    "note": "<tg-emoji emoji-id=\"6030440409241488777\">🎵</tg-emoji>", "search": "<tg-emoji emoji-id=\"5388953246486269495\">📚</tg-emoji>", "fire": "<tg-emoji emoji-id=\"5458660222102945723\">🔥</tg-emoji>", "check": "<tg-emoji emoji-id=\"5404754074685966817\">✅</tg-emoji>", "cross": "<tg-emoji emoji-id=\"5985346521103604145\">❌</tg-emoji>",
    "load": "<tg-emoji emoji-id=\"5386367538735104399\">⌛</tg-emoji>", "file": "<tg-emoji emoji-id=\"5433653135799228968\">📁</tg-emoji>", "note2": "<tg-emoji emoji-id=\"5330541850174457854\">🎶</tg-emoji>", "artist": "<tg-emoji emoji-id=\"5301237679155851799\">🎤</tg-emoji>", "clock": "<tg-emoji emoji-id=\"5440621591387980068\">🔜</tg-emoji>",
}


def _parse_emoji() -> dict[str, str]:
    out: dict[str, str] = {}
    for pair in re.split(r"[,\s]+", os.getenv("AUDIUS_EMOJI", os.getenv("YM_EMOJI", ""))):
        if "=" in pair:
            k, _, v = pair.partition("=")
            if v.isdigit():
                out[k.strip()] = f'<tg-emoji emoji-id="{v}">{_EMOJI_DEFAULT.get(k, "🎵")}</tg-emoji>'
    return out


_EMOJI: dict[str, str] = {}


def E(code: str) -> str:
    return _EMOJI.get(code, _EMOJI_DEFAULT.get(code, ""))


# ====================== БД ТРЕКОВ ======================
# audius_tracks: внутренний id (диплинки) + ключ provider:id + file_id.
# sqlite — один файл; все обращения через лок (кроме lock-free чтений через
# отдельные соединения, sqlite в WAL-режиме это спокойно переживает).

_db_lock = threading.Lock()


def _split_key(key: str) -> tuple[str, str]:
    """'jamendo:12345' -> ('jamendo', '12345'). Старые id без префикса — Audius."""
    provider, sep, native = str(key or "").partition(":")
    if not sep or not native:
        return "audius", str(key or "")
    return provider, native


def track_key(track: dict) -> str:
    """Устойчивый ключ трека: 'provider:native_id'."""
    key = str(track.get("key") or "")
    if key:
        return key
    provider = str(track.get("provider") or "audius")
    return f"{provider}:{track.get('id') or ''}"


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, timeout=15)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def db_init() -> None:
    with _db_lock, db() as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audius_tracks (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                track_id TEXT NOT NULL,
                album_id TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL,
                artist TEXT NOT NULL,
                duration_ms INTEGER DEFAULT 0,
                file_id TEXT,
                created INTEGER NOT NULL,
                hits INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        conn.execute(
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_audius_tracks_track"
            " ON audius_tracks(track_id, album_id)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_audius_tracks_hits ON audius_tracks(hits DESC)"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS user_listens (
                user_id INTEGER NOT NULL,
                track_id TEXT NOT NULL,
                genre TEXT NOT NULL DEFAULT '',
                artist TEXT NOT NULL DEFAULT '',
                title TEXT NOT NULL DEFAULT '',
                ts INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_listens_user"
            " ON user_listens(user_id, ts DESC)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_user_listens_genre"
            " ON user_listens(user_id, genre)"
        )
        # Миграция старой схемы (только Audius) на составные ключи provider:id.
        conn.execute(
            "UPDATE audius_tracks SET track_id='audius:'||track_id"
            " WHERE track_id NOT LIKE '%:%'"
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS mp3ier_users (
                id INTEGER PRIMARY KEY,
                name TEXT NOT NULL DEFAULT '',
                username TEXT NOT NULL DEFAULT '',
                avatar TEXT NOT NULL DEFAULT '',
                seconds INTEGER NOT NULL DEFAULT 0,
                likes TEXT NOT NULL DEFAULT '[]',
                playlists TEXT NOT NULL DEFAULT '[]',
                history TEXT NOT NULL DEFAULT '[]',
                updated INTEGER NOT NULL
            )
            """
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_mp3ier_users_seconds"
            " ON mp3ier_users(seconds DESC)"
        )


def _track_album_id(track: dict) -> str:
    return str(track.get("album_id") or "")


def ensure_track(track: dict) -> dict:
    """Трек из результатов поиска -> строка БД (создаёт при первом появлении)."""
    track_id = track_key(track)
    album_id = _track_album_id(track)
    title = track.get("title") or "?"
    artist = artists_of(track)
    duration_ms = int(track.get("duration_ms") or 0)
    with _db_lock, db() as conn:
        row = conn.execute(
            "SELECT id, title, artist, duration_ms, file_id, hits FROM audius_tracks"
            " WHERE track_id=? AND album_id=?",
            (track_id, album_id),
        ).fetchone()
        if row:
            return {"id": row[0], "title": row[1], "artist": row[2],
                    "duration_ms": row[3], "file_id": row[4], "hits": row[5]}
        cur = conn.execute(
            "INSERT INTO audius_tracks(track_id, album_id, title, artist, duration_ms, file_id, created)"
            " VALUES(?,?,?,?,?,NULL,?)",
            (track_id, album_id, title, artist, duration_ms, int(time.time())),
        )
        return {"id": cur.lastrowid, "title": title, "artist": artist,
                "duration_ms": duration_ms, "file_id": None, "hits": 0}


def ensure_tracks(tracks: list[dict]) -> list[dict]:
    """Батч-версия ensure_track: один коннект и одна транзакция на весь поиск
    (10 треков = 1 лок + 1 запись вместо 10)."""
    out: list[dict] = []
    with _db_lock, db() as conn:
        for track in tracks:
            track_id = track_key(track)
            album_id = _track_album_id(track)
            title = track.get("title") or "?"
            artist = artists_of(track)
            duration_ms = int(track.get("duration_ms") or 0)
            row = conn.execute(
                "SELECT id, title, artist, duration_ms, file_id, hits FROM audius_tracks"
                " WHERE track_id=? AND album_id=?",
                (track_id, album_id),
            ).fetchone()
            if row:
                out.append({"id": row[0], "title": row[1], "artist": row[2],
                            "duration_ms": row[3], "file_id": row[4], "hits": row[5]})
            else:
                cur = conn.execute(
                    "INSERT INTO audius_tracks(track_id, album_id, title, artist, duration_ms, file_id, created)"
                    " VALUES(?,?,?,?,?,NULL,?)",
                    (track_id, album_id, title, artist, duration_ms, int(time.time())),
                )
                out.append({"id": cur.lastrowid, "title": title, "artist": artist,
                            "duration_ms": duration_ms, "file_id": None, "hits": 0})
    return out


def bump_hit(row_id: int) -> None:
    """+1 к счётчику популярности трека (кэш топа инвалидируется)."""
    try:
        with _db_lock, db() as conn:
            conn.execute("UPDATE audius_tracks SET hits = hits + 1 WHERE id=?", (row_id,))
        TOP_CACHE.clear()
    except Exception as e:
        log.info("bump_hit failed: %s", e)


def top_tracks(limit: int = 5) -> list[dict]:
    with db() as conn:
        rows = conn.execute(
            "SELECT id, track_id, album_id, title, artist, duration_ms, file_id, hits"
            " FROM audius_tracks WHERE hits > 0 ORDER BY hits DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {"id": r[0], "track_id": r[1], "album_id": r[2], "title": r[3],
             "artist": r[4], "duration_ms": r[5], "file_id": r[6], "hits": r[7]}
            for r in rows
        ]


def _record_listen(user_id: int, track: dict) -> None:
    """Сохраняет жанр прослушанного трека для персональной волны."""
    genre = str(track.get("genre") or "").strip().lower()[:64]
    if not genre:
        return
    key = (int(user_id), track_key(track))
    now = time.time()
    with _db_lock:
        if _LISTEN_RECENT.get(key, 0.0) > now - 30:
            return
        _LISTEN_RECENT[key] = now
        if len(_LISTEN_RECENT) > 5000:
            cutoff = now - 300
            for old_key, ts in list(_LISTEN_RECENT.items()):
                if ts < cutoff:
                    _LISTEN_RECENT.pop(old_key, None)
        with db() as conn:
            conn.execute(
                "INSERT INTO user_listens(user_id, track_id, genre, artist, title, ts)"
                " VALUES(?,?,?,?,?,?)",
                (int(user_id), track_key(track), genre,
                 str(track.get("artist") or "")[:256],
                 str(track.get("title") or "")[:256], int(now)),
            )
            conn.execute(
                "DELETE FROM user_listens WHERE user_id=?"
                " AND rowid NOT IN (SELECT rowid FROM user_listens"
                " WHERE user_id=? ORDER BY ts DESC LIMIT 400)",
                (int(user_id), int(user_id)),
            )


def _top_genres(user_id: int, limit: int = 4) -> list[str]:
    with db() as conn:
        rows = conn.execute(
            "SELECT genre, COUNT(*) AS n FROM user_listens"
            " WHERE user_id=? AND genre<>'' GROUP BY genre"
            " ORDER BY n DESC, MAX(ts) DESC LIMIT ?",
            (int(user_id), max(1, limit)),
        ).fetchall()
    return [str(row[0]) for row in rows if row[0]]


def _wave_available(user_id: int) -> bool:
    return bool(_top_genres(user_id, 1))


def _wave_search_clients() -> list[object]:
    """Поисковые клиенты для волны в порядке приоритета (без playback-only)."""
    order = ("youtube_web", "ytmusic", "newpipe", "youtubejs", "invidious", "verome")
    out: list[object] = []
    for key in order:
        client = PROVIDERS.get(key)
        if client is not None and getattr(client, "search_enabled", True) is not False:
            out.append(client)
    if out:
        return out
    for client in PROVIDERS.values():
        if getattr(client, "search_enabled", True) is not False and callable(getattr(client, "search", None)):
            out.append(client)
    return out


def _wave_search_client():
    clients = _wave_search_clients()
    return clients[0] if clients else None


def _user_wave(user_id: int, limit: int = 10) -> list[dict]:
    """Персональная волна: параллельные жанровые подборки с ранним выходом."""
    genres = _top_genres(user_id, 4)
    clients = _wave_search_clients()
    if not genres or not clients:
        return []

    with db() as conn:
        recent_rows = conn.execute(
            "SELECT track_id, artist FROM user_listens"
            " WHERE user_id=? ORDER BY ts DESC LIMIT 60",
            (int(user_id),),
        ).fetchall()
    recently_played = {str(row[0]) for row in recent_rows if row[0]}
    recent_artists = {
        str(row[1]).strip().casefold()
        for row in recent_rows[:20]
        if row[1]
    }

    def fetch(genre: str) -> tuple[str, list[dict]]:
        for client in clients:
            try:
                wave_fn = getattr(client, "wave_genre", None)
                if callable(wave_fn):
                    tracks = wave_fn(genre, max(8, limit))
                else:
                    tracks = client.search(genre, max(8, limit))
                if tracks:
                    return genre, tracks
            except Exception as exc:
                log.info("Wave genre %s via %s failed: %s", genre, getattr(client, "name", "?"), exc)
        return genre, []

    buckets: dict[str, list[dict]] = {}
    started = time.monotonic()

    def build(allow_recent_artists: bool = False) -> list[dict]:
        out: list[dict] = []
        seen: set[str] = set()
        seen_artists: set[str] = set()
        max_depth = max((len(items) for items in buckets.values()), default=0)

        def add_track(track: dict, allow_recent_artist: bool = False) -> None:
            if len(out) >= limit or not isinstance(track, dict):
                return
            if not track.get("playable", True) or int(track.get("duration_ms") or 0) < 45000:
                return
            key = track_key(track)
            if not key or key in seen or key in recently_played:
                return
            artist = str(track.get("artist") or "").strip().casefold()
            if artist and (artist in seen_artists or (not allow_recent_artist and artist in recent_artists)):
                return
            seen.add(key)
            if artist:
                seen_artists.add(artist)
            out.append(track)

        for depth in range(max_depth):
            for genre in genres:
                items = buckets.get(genre) or []
                if depth < len(items):
                    add_track(items[depth])
                    if len(out) >= limit:
                        return out
        if len(out) < min(5, limit):
            for depth in range(max_depth):
                for genre in genres:
                    items = buckets.get(genre) or []
                    if depth < len(items):
                        add_track(items[depth], allow_recent_artist=True)
                        if len(out) >= limit:
                            return out
        return out

    workers = min(4, len(genres))
    pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="wave")
    futures = [pool.submit(fetch, genre) for genre in genres]
    deadline = started + float(os.getenv("YM_WAVE_DEADLINE", "5.0"))
    min_ready = min(5, limit)
    try:
        pending = set(futures)
        while pending:
            left = deadline - time.monotonic()
            if left <= 0:
                break
            done, pending = wait(pending, timeout=min(0.5, left), return_when=FIRST_COMPLETED)
            if not done:
                # Ни один жанр ещё не ответил — ждём до дедлайна.
                continue
            for future in done:
                try:
                    genre, tracks = future.result()
                    buckets[genre] = tracks or []
                except Exception as exc:
                    log.info("Wave worker failed: %s", exc)
            ready = build()
            # Достаточно треков для мгновенного старта — не ждём остальные жанры.
            if len(ready) >= min_ready:
                return ready
        result = build()
        if len(result) >= min_ready:
            return result
        return build(allow_recent_artists=True)
    finally:
        try:
            pool.shutdown(wait=False, cancel_futures=True)
        except TypeError:
            pool.shutdown(wait=False)


def track_row_by_deep_id(deep_id: str) -> dict | None:
    """'t123' -> строка БД (для /start-диплинка)."""
    if not re.fullmatch(r"t\d+", deep_id):
        return None
    num = int(deep_id[1:])
    with db() as conn:
        row = conn.execute(
            "SELECT id, track_id, album_id, title, artist, duration_ms, file_id"
            " FROM audius_tracks WHERE id=?",
            (num,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "track_id": row[1], "album_id": row[2],
        "title": row[3], "artist": row[4], "duration_ms": row[5],
        "file_id": row[6],
    }


def track_row_by_id(row_id: int) -> dict | None:
    """Строка БД по внутреннему id (Mini App -> подготовка файла)."""
    with db() as conn:
        row = conn.execute(
            "SELECT id, track_id, album_id, title, artist, duration_ms, file_id"
            " FROM audius_tracks WHERE id=?",
            (row_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0], "track_id": row[1], "album_id": row[2],
        "title": row[3], "artist": row[4], "duration_ms": row[5],
        "file_id": row[6],
    }


def set_file_id(row_id: int, file_id: str) -> None:
    with _db_lock, db() as conn:
        conn.execute("UPDATE audius_tracks SET file_id=? WHERE id=?", (file_id, row_id))


def cover_url(track: dict, size: str = "480x480") -> str | None:
    art = track.get("artwork") or {}
    if not art:
        return None
    return art.get(size) or art.get("480x480") or art.get("1000x1000") or art.get("150x150")


def inline_thumbnail_url(track: dict) -> str | None:
    """Telegram inline ждёт JPEG; webp-обложки FreeToUse не отдаём."""
    url = cover_url(track, "480x480")
    if not url:
        return None
    path = url.lower().split("?", 1)[0]
    return None if path.endswith(".webp") else url


# ====================== СЕРВИС ======================

SEARCHES: dict[str, dict] = {}
PROVIDERS: dict[str, object] = {}
BOT_USERNAME: str = ""
_BOT = None  # экземпляр aiogram.Bot для отправки аудио из Mini App

# ПЕРФ: кэш поисковых выдач (одинаковые запросы не дёргают API),
# кэш топа и кэш прямых ссылок (подписанные ссылки живут недолго — держим 10 мин).
SEARCH_CACHE: dict[str, tuple] = {}
WEB_SEARCH_CACHE: dict[str, tuple] = {}
WEB_WAVE_CACHE: dict[str, tuple] = {}
WEB_SUGGEST_CACHE: dict[str, tuple] = {}
WEB_LYRICS_CACHE: dict[str, tuple] = {}
SEARCH_CACHE_TTL = 300
SEARCH_PROVIDER_COOLDOWN = float(os.getenv("SEARCH_PROVIDER_COOLDOWN", "45"))
SEARCH_PROVIDER_TIMEOUT_COOLDOWN = float(os.getenv("SEARCH_PROVIDER_TIMEOUT_COOLDOWN", "12"))
TOP_CACHE: dict[str, tuple] = {}
TOP_CACHE_TTL = 60
LINK_CACHE: dict[str, tuple] = {}
LINK_CACHE_TTL = 600
TRACK_META_CACHE: dict[str, tuple[dict, float]] = {}
TRACK_META_LOCKS: dict[str, asyncio.Lock] = {}
TRACK_META_TTL = float(os.getenv("YM_TRACK_META_TTL", "1800.0"))
_SEARCH_INFLIGHT: dict[tuple[str, int], asyncio.Task] = {}
_WEB_SEARCH_INFLIGHT: dict[str, asyncio.Task] = {}
_SEARCH_PROVIDER_EXECUTORS: dict[str, ThreadPoolExecutor] = {}
_SEARCH_PROVIDER_FAIL_UNTIL: dict[str, float] = {}
_STREAM_BUILD_LOCKS: dict[int, asyncio.Lock] = {}
_CAPS = 512

# Download stage budgets (seconds). Bounded so a dead CDN/proxy cannot hold a
# user request for minutes; all overridable without editing code.
FFMPEG_TIMEOUT = float(os.getenv("YM_FFMPEG_TIMEOUT", "75"))
HTTP_DOWNLOAD_TIMEOUT = float(os.getenv("YM_HTTP_DOWNLOAD_TIMEOUT", "45"))
YTDLP_TIMEOUT = float(os.getenv("YM_YTDLP_TIMEOUT", "120"))
FAST_ALT_DURATION_TOLERANCE_MS = int(os.getenv("FAST_ALT_DURATION_TOLERANCE_MS", "10000"))
DYDKI_DIRECT_TIMEOUT = float(os.getenv("DYDKI_DIRECT_TIMEOUT", "4"))
DYDKI_READER_TIMEOUT = float(os.getenv("DYDKI_READER_TIMEOUT", "8"))
DYDKI_LOOKUP_BUDGET = float(os.getenv("DYDKI_LOOKUP_BUDGET", "10"))


def _is_timeout_error(exc: BaseException | None) -> bool:
    """True for socket/subprocess/deadline timeouts, including wrapped causes."""
    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, (TimeoutError, asyncio.TimeoutError, subprocess.TimeoutExpired, requests.exceptions.Timeout)):
            return True
        text = str(cur).lower()
        if any(marker in text for marker in ("timed out", "timeout", "бюджет запроса", "бюджет поиска")):
            return True
        cur = cur.__cause__ or cur.__context__
    return False


def _cache_put(store: dict, key: str, value, ttl: int) -> None:
    if len(store) > _CAPS:
        now = time.time()
        for k in [k for k, v in store.items() if now - v[1] > ttl]:
            store.pop(k, None)
        if len(store) > _CAPS:
            store.clear()
    store[key] = (value, time.time())


def _cache_get(store: dict, key: str, ttl: int):
    rec = store.get(key)
    if not rec:
        return None
    value, ts = rec
    if time.time() - ts > ttl:
        store.pop(key, None)
        return None
    return value


def is_allowed(user_id: int) -> bool:
    return not ALLOWED_USERS or user_id in ALLOWED_USERS


def cleanup_cache() -> None:
    now = time.time()
    for tok, rec in list(SEARCHES.items()):
        if now - rec["ts"] > CACHE_TTL:
            SEARCHES.pop(tok, None)


def human_duration(ms: int | None) -> str:
    if not ms:
        return "—"
    total = ms // 1000
    return f"{total // 60}:{total % 60:02d}"


def safe_name(name: str) -> str:
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]+', "_", name).strip(" .")
    return (name or "track")[:120]


def artists_of(track: dict) -> str:
    return track.get("artist") or "—"


def track_label(track: dict) -> str:
    return f"{artists_of(track)} — {track.get('title') or '?'}"


def results_kb(token: str, tracks: list) -> InlineKeyboardMarkup:
    rows = []
    for i, t in enumerate(tracks):
        label = track_label(t)
        if len(label) > 58:
            label = label[:57] + "…"
        rows.append([InlineKeyboardButton(text=f"{i + 1}. {label}", callback_data=f"pick:{token}:{i}")])
    return InlineKeyboardMarkup(inline_keyboard=rows)


def info_text(title: str, body: str) -> str:
    return f"{E('note')} <b>{title}</b>\n\n{body}"


def deep_link(row_id: int) -> str:
    return f"https://t.me/{BOT_USERNAME}?start=t{row_id}"


def audio_caption(title: str, artist: str, dur: str, row_id: int) -> str:
    return (
        f"{E('check')} <b>{html.escape(title)}</b>\n"
        f"{E('artist')} <i>{html.escape(artist)}</i>\n"
        f"{E('clock')} <code>{dur}</code>\n\n"
        f"{E('file')} <a href=\"{deep_link(row_id)}\">Найти трек по названию</a>"
    )


# ====================== ПРОВАЙДЕРЫ МУЗЫКИ ======================

class MusicError(Exception):
    pass


class AudiusError(MusicError):
    pass


class AudiusAuthError(AudiusError):
    pass


class ProviderError(MusicError):
    pass


def _base_track(provider: str, native_id) -> dict:
    """Пустой нормализованный трек с ключом 'provider:native_id'."""
    native = str(native_id or "")
    return {
        "provider": provider,
        "id": native,
        "key": f"{provider}:{native}",
        "title": "?",
        "artist": "—",
        "album": None,
        "album_id": "",
        "year": None,
        "genre": None,
        "isrc": None,
        "popularity": 0,
        "duration_ms": 0,
        "artwork": {},
        "stream_url": None,
        "download_url": None,
        "permalink": None,
        "playable": False,
        "preview": False,
        "ext": "mp3",
    }


def _normalize_audius(raw: dict) -> dict:
    """Сырой JSON Audius -> единый dict, с которым работает весь бот."""
    user = raw.get("user") or {}
    names = [
        a.get("name") or a.get("handle")
        for a in (raw.get("artists") or [])
        if a.get("name") or a.get("handle")
    ]
    if not names:
        name = user.get("name") or user.get("handle")
        if name:
            names = [name]
    artist = ", ".join(dict.fromkeys(names)) or "—"

    album = (raw.get("album_backlink") or {}).get("playlist_name")
    release = str(raw.get("release_date") or raw.get("created_at") or "")
    year = release[:4] if release[:4].isdigit() else None
    stream = raw.get("stream") or {}
    playable = (
        bool(raw.get("is_streamable", True))
        and not bool(raw.get("is_stream_gated", False))
        and not bool(raw.get("is_delete", False))
    )
    track = _base_track("audius", raw.get("id") or raw.get("track_id"))
    track.update({
        "track_id": raw.get("track_id"),
        "title": raw.get("title") or "?",
        "artist": artist,
        "album": album,
        "year": year,
        "genre": raw.get("genre"),
        "isrc": (raw.get("isrc") or None),
        "popularity": int(raw.get("play_count") or raw.get("favorite_count") or 0),
        "duration_ms": int(raw.get("duration") or 0) * 1000,
        "artwork": raw.get("artwork") or {},
        "stream_url": stream.get("url"),
        "permalink": raw.get("permalink"),
        "playable": playable,
    })
    return track


class AudiusClient:
    name = "audius"

    def __init__(self, base_url: str, bearer: str, api_key: str = ""):
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "ymusic_bot/2.0",
        })
        if bearer:
            self.session.headers["Authorization"] = f"Bearer {bearer}"

    def _request(self, path: str, params=None, **kwargs):
        if self.api_key:
            if params is None:
                params = {"api_key": self.api_key}
            elif isinstance(params, dict):
                params = dict(params)
                params.setdefault("api_key", self.api_key)
            else:
                params = list(params) + [("api_key", self.api_key)]
        resp = self.session.get(self.base_url + path, params=params, timeout=20, **kwargs)
        if resp.status_code in (401, 403):
            raise AudiusAuthError(f"HTTP {resp.status_code}")
        resp.raise_for_status()
        return resp

    def _json(self, path: str, params=None) -> dict:
        return self._request(path, params).json()

    def search(self, query: str, limit: int = 10) -> list[dict]:
        payload = self._json("/tracks/search", {"query": query, "limit": limit})
        return [
            t for t in (_normalize_audius(raw) for raw in payload.get("data") or [])
            if t["id"] and t["playable"]
        ]

    def trending(self, limit: int = 10) -> list[dict]:
        payload = self._json("/tracks/trending", {"limit": limit})
        return [
            t for t in (_normalize_audius(raw) for raw in payload.get("data") or [])
            if t["id"] and t["playable"]
        ]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        try:
            payload = self._json(f"/tracks/{track_id}")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            raise
        raw = payload.get("data")
        if not raw:
            return None
        track = _normalize_audius(raw)
        return track if track["id"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        ids = [str(tid) for tid in track_ids if tid]
        if not ids:
            return []
        payload = self._json("/tracks", [("id", tid) for tid in ids])
        by_id = {
            t["id"]: t
            for t in (_normalize_audius(raw) for raw in payload.get("data") or [])
            if t["id"] and t["playable"]
        }
        return [by_id[tid] for tid in ids if tid in by_id]

    def stream_url(self, track_id: str) -> str | None:
        """Свежая подписанная ссылка на MP3 (редирект /stream)."""
        try:
            resp = self._request(f"/tracks/{track_id}/stream", allow_redirects=False)
        except Exception as e:
            log.info("stream resolve failed for %s: %s", track_id, e)
            return None
        if resp.status_code in (301, 302, 303, 307, 308):
            return resp.headers.get("Location")
        return resp.url if resp.ok else None

    def resolve_stream(self, track: dict) -> str | None:
        """Свежая ссылка на MP3 (ссылки из поиска быстро протухают)."""
        track_id = track.get("id") or track.get("track_id")
        if not track_id:
            return None
        return self.stream_url(str(track_id))

    def download(self, url: str, dst: Path) -> None:
        with self.session.get(url, stream=True, timeout=60, allow_redirects=True) as resp:
            resp.raise_for_status()
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if ctype and "audio" not in ctype and "octet-stream" not in ctype:
                raise AudiusError(f"неожиданный Content-Type: {ctype}")
            with dst.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        fh.write(chunk)


class JamendoClient:
    name = "jamendo"

    def __init__(self, client_id: str, base_url: str = JAMENDO_BASE_URL):
        self.client_id = client_id
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "ymusic_bot/2.0",
        })

    def _request(self, path: str, params: dict) -> list[dict]:
        params = dict(params)
        params.update({"client_id": self.client_id, "format": "json"})
        resp = self.session.get(self.base_url + path, params=params, timeout=20)
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as e:
            raise ProviderError(f"Jamendo: некорректный JSON: {e}") from e
        headers = payload.get("headers") or {}
        if headers.get("status") != "success":
            raise ProviderError(headers.get("error_message") or "Jamendo: ошибка API")
        return payload.get("results") or []

    def search(self, query: str, limit: int = 10) -> list[dict]:
        raw = self._request("/tracks/", {
            "search": query,
            "limit": limit,
            "audioformat": "mp32",
            "imagesize": "500",
            "include": "musicinfo",
        })
        return [t for t in (self._normalize(r) for r in raw) if t["playable"]]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        raw = self._request("/tracks/", {
            "id": track_id,
            "audioformat": "mp32",
            "imagesize": "500",
            "include": "musicinfo",
        })
        if not raw:
            return None
        track = self._normalize(raw[0])
        return track if track["playable"] else None

    def minimal_track_for_row(self, track_id: str, row: dict) -> dict | None:
        """Быстрый трек из строки БД без сетевого /tracks/{id} для стрима."""
        if not track_id:
            return None
        title = _clean_text(row.get("title") or "?") or "?"
        artist = _clean_text(row.get("artist") or "")
        duration_ms = int(row.get("duration_ms") or 0)
        track = _base_track("yandex", track_id)
        track.update({
            "title": title,
            "artist": artist or "—",
            "duration_ms": duration_ms,
            "permalink": f"https://music.yandex.ru/track/{track_id}",
            "playable": True,
            "ext": "mp3",
        })
        return track

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("Jamendo get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        try:
            fresh = self.get_track(str(track.get("id") or ""))
        except Exception as e:
            log.info("Jamendo resolve_stream failed: %s", e)
            fresh = None
        if fresh:
            return fresh.get("download_url") or fresh.get("stream_url")
        return track.get("download_url") or track.get("stream_url")

    def _normalize(self, raw: dict) -> dict:
        track = _base_track("jamendo", raw.get("id"))
        image = raw.get("image") or raw.get("album_image") or ""
        artwork = {}
        if image:
            artwork = {"150x150": image, "480x480": image, "1000x1000": image}
        musicinfo = raw.get("musicinfo") or {}
        genres = (musicinfo.get("tags") or {}).get("genres") or []
        release = str(raw.get("releasedate") or "")
        audio = raw.get("audio")
        # audiodownload отдаёт MP3 с Content-Type: text/html — для inline и
        # скачивания используем подписанный audio (audio/mpeg), при истечении
        # токена resolve_stream() перезапрашивает трек.
        track.update({
            "title": raw.get("name") or "?",
            "artist": raw.get("artist_name") or "—",
            "album": raw.get("album_name") or None,
            "album_id": str(raw.get("album_id") or ""),
            "year": release[:4] if release[:4].isdigit() else None,
            "genre": ", ".join(genres) or None,
            "duration_ms": int(float(raw.get("duration") or 0) * 1000),
            "artwork": artwork,
            "stream_url": audio,
            "download_url": None,
            "permalink": raw.get("shareurl") or raw.get("shorturl"),
            "playable": bool(audio),
        })
        return track


class FreeToUseClient:
    name = "ftu"

    def __init__(self, base_url: str = FREETOUSE_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "ymusic_bot/2.0",
        })

    def _request(self, path: str, params: dict | None = None):
        resp = self.session.get(self.base_url + path, params=params, timeout=20)
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as e:
            raise ProviderError(f"FreeToUse: некорректный JSON: {e}") from e
        if not payload.get("ok", False):
            raise ProviderError("FreeToUse: ошибка API")
        return payload.get("data")

    def search(self, query: str, limit: int = 10) -> list[dict]:
        data = self._request("/music/tracks/search", {"query": query, "limit": limit}) or []
        if isinstance(data, dict):
            data = data.get("tracks") or data.get("items") or []
        return [t for t in (self._normalize(r) for r in data) if t["playable"]]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        data = self._request(f"/music/tracks/{track_id}")
        if isinstance(data, list):
            data = data[0] if data else None
        if not data:
            return None
        track = self._normalize(data)
        return track if track["playable"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("FreeToUse get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        try:
            fresh = self.get_track(str(track.get("id") or ""))
        except Exception as e:
            log.info("FreeToUse resolve_stream failed: %s", e)
            fresh = None
        if fresh:
            return fresh.get("download_url") or fresh.get("stream_url")
        return track.get("download_url") or track.get("stream_url")

    def _normalize(self, raw: dict) -> dict:
        track = _base_track("ftu", raw.get("id"))
        names: list[str] = []
        for item in raw.get("artists") or []:
            name = None
            if isinstance(item, (list, tuple)) and len(item) > 1 and isinstance(item[1], dict):
                name = item[1].get("name")
            elif isinstance(item, dict):
                name = item.get("name")
            if name:
                names.append(name)
        thumbs = raw.get("thumbnails") or {}
        artwork = {}
        if thumbs.get("sm"):
            artwork["150x150"] = thumbs["sm"]
        if thumbs.get("md"):
            artwork["480x480"] = thumbs["md"]
        if thumbs.get("lg") or thumbs.get("xl"):
            artwork["1000x1000"] = thumbs.get("lg") or thumbs.get("xl")
        files = raw.get("files") or {}
        mp3 = files.get("mp3")
        release = str(raw.get("release_date") or "")
        track.update({
            "title": raw.get("title") or "?",
            "artist": ", ".join(dict.fromkeys(names)) or "—",
            "album": raw.get("record_label") or None,
            "year": release[:4] if release[:4].isdigit() else None,
            "genre": raw.get("genre") or None,
            "duration_ms": int(float(raw.get("duration") or 0) * 1000),
            "artwork": artwork,
            "stream_url": mp3,
            "download_url": mp3,
            "permalink": None,
            "playable": bool(mp3),
        })
        return track


def _parse_duration_ms(value) -> int:
    """'5:20', '165.64', 203 -> миллисекунды."""
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        return int(float(value) * 1000)
    text = str(value).strip().replace(",", ".")
    if not text:
        return 0
    try:
        if ":" in text:
            total = 0.0
            for part in text.split(":"):
                total = total * 60 + float(part)
            return int(total * 1000)
        return int(float(text) * 1000)
    except (TypeError, ValueError):
        return 0


def _runs_text(obj) -> str:
    if not isinstance(obj, dict):
        return ""
    if "simpleText" in obj:
        return str(obj.get("simpleText") or "")
    return "".join(
        str(run.get("text") or "")
        for run in (obj.get("runs") or [])
        if isinstance(run, dict)
    )


def _clean_text(value) -> str:
    text = html.unescape(str(value or ""))
    text = text.replace("\\u0026", "&").replace("\\/", "/")
    return text.replace("\xa0", " ").strip()


def _parse_kuwo_json(text: str) -> dict:
    """Kuwo отдаёт почти-JSON с одинарными кавычками и HTML-сущностями."""
    text = (text or "").strip()
    if not text:
        return {}
    try:
        return json.loads(text)
    except ValueError:
        pass
    try:
        return ast.literal_eval(text)
    except (ValueError, SyntaxError):
        fixed = re.sub(r"\bnull\b", "None", text)
        fixed = re.sub(r"\btrue\b", "True", fixed)
        fixed = re.sub(r"\bfalse\b", "False", fixed)
        try:
            return ast.literal_eval(fixed)
        except (ValueError, SyntaxError) as e:
            raise ProviderError(f"Kuwo: некорректный ответ: {e}") from e


class SoundCloudClient:
    """SoundCloud public API (client_id берём из JS сайта). Полные треки."""

    name = "soundcloud"

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Referer": "https://soundcloud.com/",
        })
        self.client_id: str | None = None
        self._client_ts = 0.0
        self._lock = threading.Lock()

    def _extract_client_id(self) -> str:
        resp = self.session.get("https://soundcloud.com/", timeout=20)
        resp.raise_for_status()
        scripts = re.findall(r'https://a-v2\.sndcdn\.com/assets/[^"\']+\.js', resp.text)
        scripts += [
            "https://a-v2.sndcdn.com/assets/" + name
            for name in re.findall(r'/assets/[^"\']+\.js', resp.text)
        ]
        for src in list(dict.fromkeys(scripts))[:14]:
            try:
                js = self.session.get(src, timeout=20).text
            except Exception:
                continue
            match = re.search(r'client_id\s*[:=]\s*"([A-Za-z0-9]{20,})"', js)
            if match:
                return match.group(1)
        raise ProviderError("SoundCloud: не удалось получить client_id")

    def _ensure_client(self) -> None:
        with self._lock:
            if self.client_id and time.time() - self._client_ts < 6 * 3600:
                return
            self.client_id = self._extract_client_id()
            self._client_ts = time.time()

    def _api(self, path: str, params: dict | None = None, absolute: bool = False):
        last_error: Exception | None = None
        for attempt in range(2):
            try:
                self._ensure_client()
            except Exception as e:
                last_error = e
                break
            query = dict(params or {})
            query["client_id"] = self.client_id
            url = path if absolute else "https://api-v2.soundcloud.com" + path
            try:
                resp = self.session.get(url, params=query, timeout=20)
            except Exception as e:
                last_error = e
                break
            if resp.status_code in (401, 403) and attempt == 0:
                self.client_id = None
                continue
            resp.raise_for_status()
            try:
                return resp.json()
            except ValueError as e:
                raise ProviderError(f"SoundCloud: некорректный JSON: {e}") from e
        raise ProviderError(f"SoundCloud: {last_error or 'доступ запрещён'}")

    def search(self, query: str, limit: int = 10) -> list[dict]:
        payload = self._api("/search/tracks", {
            "q": query,
            "limit": max(1, min(limit, 50)),
            "filter": "streamable",
            "linked_partitioning": 1,
        })
        return [t for t in (self._normalize(r) for r in payload.get("collection") or []) if t and t["playable"]]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        try:
            raw = self._api(f"/tracks/{track_id}")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            raise
        track = self._normalize(raw)
        return track if track and track["playable"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("SoundCloud get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        transcoding = track.get("_transcoding")
        auth = track.get("_track_auth")
        if not transcoding:
            try:
                fresh = self.get_track(str(track.get("id") or ""))
            except Exception as e:
                log.info("SoundCloud resolve failed: %s", e)
                fresh = None
            if fresh:
                transcoding = fresh.get("_transcoding")
                auth = fresh.get("_track_auth")
                if not transcoding:
                    return fresh.get("download_url") or fresh.get("stream_url")
        if not transcoding:
            return None
        try:
            payload = self._api(transcoding, {"track_authorization": auth}, absolute=True)
        except Exception as e:
            log.info("SoundCloud transcoding failed: %s", e)
            return None
        return payload.get("url") if isinstance(payload, dict) else None

    def _normalize(self, raw: dict) -> dict | None:
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        user = raw.get("user") or {}
        title = _clean_text(raw.get("title") or "?")
        artist = _clean_text(user.get("username") or user.get("full_name") or "SoundCloud")
        duration_ms = int(raw.get("duration") or raw.get("full_duration") or 0)
        artwork_url = raw.get("artwork_url") or user.get("avatar_url") or ""
        if artwork_url:
            artwork_url = artwork_url.replace("-large", "-t500x500")
        artwork = {}
        if artwork_url:
            artwork = {"150x150": artwork_url, "480x480": artwork_url, "1000x1000": artwork_url}

        transcodings = (raw.get("media") or {}).get("transcodings") or []
        chosen = None
        for item in transcodings:
            fmt = item.get("format") or {}
            if fmt.get("protocol") == "progressive" and "mpeg" in str(fmt.get("mime_type") or ""):
                chosen = item
                break
        if chosen is None:
            for item in transcodings:
                fmt = item.get("format") or {}
                if fmt.get("protocol") == "hls" and "mpeg" in str(fmt.get("mime_type") or ""):
                    chosen = item
                    break
        if chosen is None and transcodings:
            chosen = transcodings[0]

        ext = "mp3" if chosen and (chosen.get("format") or {}).get("protocol") == "progressive" else "hls"
        playable = (
            bool(chosen)
            and ext == "mp3"
            and bool(raw.get("streamable", True))
            and duration_ms >= 45000
        )
        track = _base_track("soundcloud", raw.get("id"))
        track.update({
            "title": title,
            "artist": artist,
            "album": None,
            "duration_ms": duration_ms,
            "artwork": artwork,
            "stream_url": None,
            "download_url": None,
            "permalink": raw.get("permalink_url"),
            "playable": playable,
            "ext": ext,
            "_transcoding": chosen.get("url") if chosen else None,
            "_track_auth": raw.get("track_authorization"),
        })
        return track


class JioSaavnClient:
    """JioSaavn: огромный каталог мейнстрима, полные MP3 320 kbps без ключей."""

    name = "jiosaavn"
    DES_KEY = b"38346591"

    def __init__(self, base_url: str = JIOSAAVN_BASE_URL):
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Referer": "https://www.jiosaavn.com/",
        })

    def _request(self, call: str, params: dict):
        query = {
            "__call": call,
            "_format": "json",
            "_marker": "0",
            "api_version": "4",
            "ctx": "web6dot0",
        }
        query.update(params)
        resp = self.session.get(self.base_url, params=query, timeout=20)
        resp.raise_for_status()
        try:
            payload = resp.json()
        except ValueError as e:
            raise ProviderError(f"JioSaavn: некорректный JSON: {e}") from e
        if isinstance(payload, dict) and payload.get("error"):
            raise ProviderError(f"JioSaavn: {payload['error']}")
        return payload

    def _decrypt(self, encrypted: str) -> str | None:
        if not encrypted:
            return None
        try:
            from Crypto.Cipher import DES
        except Exception as e:
            raise ProviderError("JioSaavn: нужен pycryptodome (pip install pycryptodome)") from e
        try:
            data = base64.b64decode(encrypted)
            raw = DES.new(self.DES_KEY, DES.MODE_ECB).decrypt(data)
        except Exception:
            return None
        if raw:
            pad = raw[-1]
            if 1 <= pad <= 8:
                raw = raw[:-pad]
        url = raw.decode("utf-8", "ignore").strip()
        if not url.startswith("http"):
            return None
        return url.replace("_96.mp4", "_320.mp4")

    def search(self, query: str, limit: int = 10) -> list[dict]:
        payload = self._request("search.getResults", {
            "q": query,
            "p": 1,
            "n": max(1, min(limit, 50)),
        })
        return [t for t in (self._normalize(r) for r in payload.get("results") or []) if t and t["playable"]]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        payload = self._request("song.getDetails", {"pids": track_id})
        if not isinstance(payload, dict):
            return None
        raw = payload.get(str(track_id)) or next(iter(payload.values()), None)
        if not isinstance(raw, dict):
            return None
        track = self._normalize(raw)
        return track if track and track["playable"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("JioSaavn get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        try:
            fresh = self.get_track(str(track.get("id") or ""))
        except Exception as e:
            log.info("JioSaavn resolve failed: %s", e)
            fresh = None
        if fresh:
            return fresh.get("download_url") or fresh.get("stream_url")
        return track.get("download_url") or track.get("stream_url")

    def _normalize(self, raw: dict) -> dict | None:
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        more = raw.get("more_info") or {}
        title = _clean_text(raw.get("title") or raw.get("song") or "?")

        names: list[str] = []
        artist_map = more.get("artistMap") or {}
        for key in ("primary_artists",):
            for item in artist_map.get(key) or []:
                name = item.get("name") if isinstance(item, dict) else None
                if name:
                    names.append(_clean_text(name))
        if not names:
            for key in ("primary_artists", "singers"):
                value = more.get(key) or raw.get(key)
                if value:
                    names.extend(_clean_text(part) for part in str(value).split(","))
        artist = ", ".join(dict.fromkeys(n for n in names if n)) or "—"

        album = _clean_text(more.get("album") or raw.get("subtitle") or "") or None
        year = str(raw.get("year") or more.get("year") or "")
        duration_value = more.get("duration") or raw.get("duration") or 0
        try:
            duration_ms = int(float(duration_value) * 1000)
        except (TypeError, ValueError):
            duration_ms = 0

        image = raw.get("image") or more.get("image") or ""
        artwork = {}
        if image:
            image = image.replace("150x150", "500x500").replace("50x50", "500x500")
            artwork = {"150x150": image, "480x480": image, "1000x1000": image}

        encrypted = (
            more.get("encrypted_media_url")
            or more.get("encrypted_drm_media_url")
            or raw.get("encrypted_media_url")
            or raw.get("encrypted_drm_media_url")
            or ""
        )
        stream = self._decrypt(encrypted)
        playable = bool(stream) and duration_ms >= 45000
        track = _base_track("jiosaavn", raw.get("id"))
        track.update({
            "title": title,
            "artist": artist,
            "album": album,
            "year": year[:4] if year[:4].isdigit() else None,
            "duration_ms": duration_ms,
            "artwork": artwork,
            "stream_url": stream,
            "download_url": stream,
            "permalink": raw.get("perma_url"),
            "playable": playable,
            "preview": False,
            "ext": "mp4",
        })
        return track


class KuwoClient:
    """Kuwo: мейнстрим-каталог, прямые MP3-ссылки без ключей."""

    name = "kuwo"

    def __init__(self, search_url: str = KUWO_SEARCH_URL, stream_url: str = KUWO_STREAM_URL):
        self.search_url = search_url
        self.stream_url = stream_url
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json,text/plain,*/*",
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Referer": "https://www.kuwo.cn/",
        })

    def search(self, query: str, limit: int = 10) -> list[dict]:
        params = {
            "all": query,
            "ft": "music",
            "itemset": "web_2013",
            "client": "kt",
            "pn": 0,
            "rn": max(1, min(limit * 2, 50)),
            "rformat": "json",
            "encoding": "utf8",
        }
        resp = self.session.get(self.search_url, params=params, timeout=20)
        resp.raise_for_status()
        payload = _parse_kuwo_json(resp.text)
        out: list[dict] = []
        for raw in payload.get("abslist") or []:
            track = self._normalize(raw)
            if track and track["playable"]:
                out.append(track)
            if len(out) >= limit:
                break
        return out

    def get_track(self, track_id: str, hint: dict | None = None) -> dict | None:
        rid = str(track_id or "").replace("MUSIC_", "")
        if not rid:
            return None
        if hint:
            title = hint.get("title") or ""
            artist = hint.get("artist") or ""
            query = f"{artist} {title}".strip()
            if query:
                try:
                    for track in self.search(query, 10):
                        if track["id"] == rid:
                            return track
                except Exception as e:
                    log.info("Kuwo hint search failed: %s", e)
        url = self._stream_url(rid)
        if not url:
            return None
        track = _base_track("kuwo", rid)
        track.update({
            "title": (hint or {}).get("title") or "?",
            "artist": (hint or {}).get("artist") or "—",
            "duration_ms": int((hint or {}).get("duration_ms") or 0),
            "stream_url": url,
            "download_url": url,
            "playable": True,
            "ext": "mp3",
        })
        return track

    def get_track_for_row(self, track_id: str, row: dict) -> dict | None:
        return self.get_track(track_id, hint=row)

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("Kuwo get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        rid = str(track.get("id") or "").replace("MUSIC_", "")
        if not rid:
            return track.get("download_url") or track.get("stream_url")
        return self._stream_url(rid) or track.get("download_url") or track.get("stream_url")

    def _stream_url(self, rid: str) -> str | None:
        try:
            resp = self.session.get(self.stream_url, params={
                "type": "convert_url3",
                "rid": f"MUSIC_{rid}",
                "format": "mp3",
                "response": "url",
            }, timeout=20)
            resp.raise_for_status()
            text = (resp.text or "").strip()
            if text.startswith("http"):
                return text
            payload = _parse_kuwo_json(text)
            url = payload.get("url")
            return url if isinstance(url, str) and url.startswith("http") else None
        except Exception as e:
            log.info("Kuwo stream resolve failed (%s): %s", rid, e)
            return None

    def _normalize(self, raw: dict) -> dict | None:
        if not isinstance(raw, dict):
            return None
        rid = str(raw.get("MUSICRID") or "").replace("MUSIC_", "")
        if not rid:
            return None
        title = _clean_text(raw.get("SONGNAME") or "?")
        if re.search(r"[\u4e00-\u9fff]", title):
            title = re.split(r"[-|]", title)[0].strip() or title
        artist = _clean_text(raw.get("ARTIST") or "—")
        if " - " in title:
            left, _, right = title.partition(" - ")
            left, right = left.strip(), right.strip()
            if left and right and len(left) <= 40:
                artist, title = left, right
        album = _clean_text(raw.get("ALBUM") or "") or None
        try:
            duration_ms = int(float(raw.get("DURATION") or 0) * 1000)
        except (TypeError, ValueError):
            duration_ms = 0

        picture = str(raw.get("web_albumpic_short") or "")
        artwork = {}
        if picture:
            if picture.startswith("http"):
                path = picture
                artwork = {"150x150": path, "480x480": path, "1000x1000": path}
            else:
                path = re.sub(r"^\d+/", "", picture)
                for size, px in (("150x150", 150), ("480x480", 500), ("1000x1000", 1000)):
                    artwork[size] = f"https://img1.kuwo.cn/star/albumcover/{px}/{path}"

        playable = (
            duration_ms >= 45000
            and "片段" not in title
            and "铃声" not in title
            and "试听" not in title
        )
        track = _base_track("kuwo", rid)
        track.update({
            "title": title,
            "artist": artist,
            "album": album,
            "duration_ms": duration_ms,
            "artwork": artwork,
            "stream_url": None,
            "download_url": None,
            "permalink": None,
            "playable": playable,
            "preview": False,
            "ext": "mp3",
        })
        return track


class OpenverseClient:
    """Openverse: бесплатный агрегатор CC-аудио (Jamendo, FMA, ccMixter и др.)."""

    name = "openverse"

    def __init__(self, base_url: str = OPENVERSE_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "ymusic_bot/2.0",
        })

    def _json(self, path: str, params: dict | None = None):
        resp = self.session.get(self.base_url + path, params=params, timeout=20)
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError as e:
            raise ProviderError(f"Openverse: некорректный JSON: {e}") from e

    def search(self, query: str, limit: int = 10) -> list[dict]:
        payload = self._json("/audio/", {
            "q": query,
            "page_size": max(1, min(limit, 20)),
        })
        return [t for t in (self._normalize(r) for r in payload.get("results") or []) if t and t["playable"]]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        try:
            raw = self._json(f"/audio/{track_id}/")
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code == 404:
                return None
            raise
        track = self._normalize(raw)
        return track if track and track["playable"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("Openverse get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        return track.get("download_url") or track.get("stream_url")

    def _normalize(self, raw: dict) -> dict | None:
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        url = raw.get("url")
        if not url:
            return None
        filetype = str(raw.get("filetype") or "").lower()
        if "mp3" in filetype:
            ext = "mp3"
        elif "ogg" in filetype:
            ext = "ogg"
        elif "wav" in filetype:
            ext = "wav"
        elif "flac" in filetype:
            ext = "flac"
        else:
            ext = "mp3"
        duration_ms = int(raw.get("duration") or 0)
        thumbnail = raw.get("thumbnail") or ""
        artwork = {}
        if thumbnail:
            artwork = {"150x150": thumbnail, "480x480": thumbnail, "1000x1000": thumbnail}
        title = _clean_text(raw.get("title") or "?")
        artist = _clean_text(raw.get("creator") or "Openverse")
        track = _base_track("openverse", raw.get("id"))
        track.update({
            "title": title,
            "artist": artist,
            "album": None,
            "genre": ", ".join(raw.get("genres") or []) or None,
            "duration_ms": duration_ms,
            "artwork": artwork,
            "stream_url": url,
            "download_url": url,
            "permalink": raw.get("foreign_landing_url"),
            "playable": duration_ms == 0 or duration_ms >= 30000,
            "preview": False,
            "ext": ext,
        })
        return track


class CCMixterClient:
    """ccMixter: свободная музыка, прямые MP3 без ключей."""

    name = "ccmixter"

    def __init__(self, base_url: str = CCMIXTER_BASE_URL):
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "ymusic_bot/2.0",
        })

    def _json(self, params: dict):
        query = {"f": "json"}
        query.update(params)
        resp = self.session.get(self.base_url, params=query, timeout=20)
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError as e:
            raise ProviderError(f"ccMixter: некорректный JSON: {e}") from e

    def search(self, query: str, limit: int = 10) -> list[dict]:
        payload = self._json({"search": query, "limit": max(1, min(limit, 20))})
        return [t for t in (self._normalize(r) for r in payload or []) if t and t["playable"]]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        payload = self._json({"ids": track_id})
        raw = payload[0] if isinstance(payload, list) and payload else None
        if not isinstance(raw, dict):
            return None
        track = self._normalize(raw)
        return track if track and track["playable"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("ccMixter get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        return track.get("download_url") or track.get("stream_url")

    def _normalize(self, raw: dict) -> dict | None:
        if not isinstance(raw, dict) or not raw.get("upload_id"):
            return None
        files = raw.get("files") or []
        audio = None
        for item in files:
            name = str(item.get("file_name") or "").lower()
            fmt = str((item.get("file_format_info") or {}).get("format-name") or "").lower()
            if name.endswith(".mp3") or "mp3" in fmt:
                audio = item
                break
        if audio is None and files:
            audio = files[0]
        url = audio.get("download_url") if isinstance(audio, dict) else None
        if not url:
            return None
        duration_ms = _parse_duration_ms((audio.get("file_format_info") or {}).get("ps"))
        title = _clean_text(raw.get("upload_name") or "?")
        artist = _clean_text(raw.get("user_real_name") or raw.get("user_name") or "ccMixter")
        track = _base_track("ccmixter", raw.get("upload_id"))
        track.update({
            "title": title,
            "artist": artist,
            "album": None,
            "duration_ms": duration_ms,
            "artwork": {},
            "stream_url": url,
            "download_url": url,
            "permalink": raw.get("file_page_url"),
            "playable": duration_ms == 0 or duration_ms >= 30000,
            "preview": False,
            "ext": "mp3",
        })
        return track


class InternetArchiveClient:
    """Internet Archive: публичные аудиозаписи, прямые MP3 + обложка item."""

    name = "archive"

    def __init__(self, base_url: str = INTERNET_ARCHIVE_BASE_URL):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "ymusic_bot/2.0",
        })

    def _json(self, path: str, params=None):
        resp = self.session.get(self.base_url + path, params=params, timeout=20)
        resp.raise_for_status()
        try:
            return resp.json()
        except ValueError as e:
            raise ProviderError(f"Internet Archive: некорректный JSON: {e}") from e

    def search(self, query: str, limit: int = 10) -> list[dict]:
        params = [
            ("q", f"title:({query}) AND mediatype:audio"),
            ("fl[]", "identifier"),
            ("fl[]", "title"),
            ("fl[]", "creator"),
            ("rows", str(max(1, min(limit * 2, 30)))),
            ("page", "1"),
            ("output", "json"),
        ]
        payload = self._json("/advancedsearch.php", params)
        out: list[dict] = []
        for doc in (payload.get("response") or {}).get("docs") or []:
            try:
                track = self._track_from_item(doc)
            except Exception as e:
                log.info("Internet Archive item failed: %s", e)
                continue
            if track:
                out.append(track)
            if len(out) >= limit:
                break
        return out

    def get_track(self, track_id: str) -> dict | None:
        identifier, _, filename = str(track_id or "").partition("|")
        if not identifier:
            return None
        track = self._track_from_item({"identifier": identifier}, filename_hint=filename)
        return track

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("Internet Archive get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        return track.get("download_url") or track.get("stream_url")

    def _track_from_item(self, doc: dict, filename_hint: str = "") -> dict | None:
        identifier = str(doc.get("identifier") or "")
        if not identifier:
            return None
        meta = self._json(f"/metadata/{quote(identifier, safe='')}")
        metadata = meta.get("metadata") or {}
        if str(metadata.get("access-restricted-item") or "").lower() == "true":
            return None
        files = meta.get("files") or []
        mp3 = None
        for item in files:
            name = str(item.get("name") or "")
            fmt = str(item.get("format") or "").lower()
            if filename_hint and name == filename_hint:
                mp3 = item
                break
            if name.lower().endswith(".mp3") or "mp3" in fmt:
                mp3 = item
                if not filename_hint:
                    break
        if not isinstance(mp3, dict):
            return None
        filename = str(mp3.get("name") or "")
        if not filename:
            return None
        url = (
            f"https://archive.org/download/{quote(identifier, safe='')}/"
            f"{quote(filename, safe='')}"
        )
        title = _clean_text(mp3.get("title") or metadata.get("title") or doc.get("title") or "?")
        artist = _clean_text(mp3.get("artist") or metadata.get("creator") or doc.get("creator") or "Internet Archive")
        album = _clean_text(mp3.get("album") or metadata.get("title") or "") or None
        duration_ms = _parse_duration_ms(mp3.get("length"))
        art = f"https://archive.org/services/img/{quote(identifier, safe='')}"
        artwork = {"150x150": art, "480x480": art, "1000x1000": art}
        track = _base_track("archive", f"{identifier}|{filename}")
        track.update({
            "title": title,
            "artist": artist,
            "album": album,
            "duration_ms": duration_ms,
            "artwork": artwork,
            "stream_url": url,
            "download_url": url,
            "permalink": f"https://archive.org/details/{identifier}",
            "playable": True,
            "preview": False,
            "ext": "mp3",
        })
        return track


class MusicBrainzClient:
    """MusicBrainz: канонические метаданные (ISRC, год, релиз, обложка)."""

    name = "musicbrainz"

    def __init__(self, base_url: str = MUSICBRAINZ_BASE_URL,
                 user_agent: str = MUSICBRAINZ_USER_AGENT):
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": user_agent,
        })
        self._lock = threading.Lock()
        self._last = 0.0

    def _json(self, path: str, params=None) -> dict:
        with self._lock:
            wait = 1.05 - (time.time() - self._last)
            if wait > 0:
                time.sleep(wait)
            self._last = time.time()
        resp = self.session.get(self.base_url + path, params=params, timeout=15)
        resp.raise_for_status()
        return resp.json()

    def search(self, query: str, limit: int = 10) -> list[dict]:
        payload = self._json("/recording", {
            "query": query,
            "fmt": "json",
            "limit": max(1, min(limit, 25)),
        })
        out: list[dict] = []
        for rec in payload.get("recordings") or []:
            try:
                track = self._normalize(rec)
            except Exception:
                continue
            if track:
                out.append(track)
        return out

    def _normalize(self, rec: dict) -> dict | None:
        rid = str(rec.get("id") or "")
        if not rid:
            return None
        names: list[str] = []
        for credit in rec.get("artist-credit") or []:
            if not isinstance(credit, dict):
                continue
            artist = credit.get("artist") or {}
            name = artist.get("name") or credit.get("name")
            if name:
                names.append(name)
        releases = rec.get("releases") or []
        release = releases[0] if releases else {}
        date = str(release.get("date") or "")
        year = date[:4] if date[:4].isdigit() else None
        isrcs = rec.get("isrcs") or []
        track = _base_track("musicbrainz", rid)
        artwork = {}
        release_id = release.get("id")
        if release_id:
            art = f"https://coverartarchive.org/release/{release_id}/front-500"
            artwork = {"150x150": art, "480x480": art, "1000x1000": art}
        track.update({
            "title": _clean_text(rec.get("title") or "?"),
            "artist": ", ".join(dict.fromkeys(names)) or "—",
            "album": _clean_text(release.get("title") or "") or None,
            "year": year,
            "isrc": (str(isrcs[0]).upper() if isrcs else None),
            "artwork": artwork,
            "playable": False,
            "permalink": f"https://musicbrainz.org/recording/{rid}",
        })
        return track


class LastFmClient:
    """Last.fm: популярность и похожие треки (нужен API-ключ)."""

    name = "lastfm"

    def __init__(self, api_key: str = LASTFM_API_KEY, base_url: str = LASTFM_BASE_URL):
        self.api_key = api_key
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "MP3ier/1.0",
        })

    def search(self, query: str, limit: int = 10) -> list[dict]:
        if not self.api_key:
            return []
        resp = self.session.get(self.base_url, params={
            "method": "track.search",
            "track": query,
            "api_key": self.api_key,
            "format": "json",
            "limit": max(1, min(limit, 30)),
        }, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
        items = ((payload.get("results") or {}).get("trackmatches") or {}).get("track") or []
        if isinstance(items, dict):
            items = [items]
        out: list[dict] = []
        for it in items:
            name = _clean_text(it.get("name") or "")
            artist = _clean_text(it.get("artist") or "")
            if not name:
                continue
            mbid = str(it.get("mbid") or "")
            track = _base_track("lastfm", mbid or f"{artist}|{name}")
            image = ""
            images = it.get("image") or []
            if isinstance(images, list) and images:
                image = (images[-1] or {}).get("#text") or ""
            artwork = {}
            if image:
                artwork = {"150x150": image, "480x480": image, "1000x1000": image}
            track.update({
                "title": name,
                "artist": artist or "—",
                "artwork": artwork,
                "popularity": int(it.get("listeners") or 0),
                "playable": False,
            })
            out.append(track)
        return out


class DiscogsClient:
    """Discogs: релизы, жанры, годы, обложки (нужен токен)."""

    name = "discogs"

    def __init__(self, token: str = DISCOGS_TOKEN, base_url: str = DISCOGS_BASE_URL):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "Accept": "application/json",
            "User-Agent": "MP3ier/1.0",
        })
        if token:
            self.session.headers["Authorization"] = f"Discogs token={token}"

    def search(self, query: str, limit: int = 10) -> list[dict]:
        if not self.token:
            return []
        resp = self.session.get(self.base_url + "/database/search", params={
            "q": query,
            "type": "release",
            "per_page": max(1, min(limit, 25)),
        }, timeout=15)
        resp.raise_for_status()
        payload = resp.json()
        out: list[dict] = []
        for it in payload.get("results") or []:
            title = _clean_text(it.get("title") or "")
            if not title:
                continue
            artist, sep, name = title.partition(" - ")
            if not sep:
                artist, name = "", title
            rid = str(it.get("id") or it.get("master_id") or "")
            if not rid:
                continue
            year = str(it.get("year") or "")
            genres = it.get("genre") or []
            cover = it.get("cover_image") or it.get("thumb") or ""
            artwork = {}
            if cover:
                artwork = {"150x150": cover, "480x480": cover, "1000x1000": cover}
            track = _base_track("discogs", rid)
            track.update({
                "title": name or title,
                "artist": artist or "—",
                "album": name or None,
                "year": year if year.isdigit() else None,
                "genre": (genres[0] if genres else None),
                "artwork": artwork,
                "playable": False,
                "permalink": it.get("uri") or None,
            })
            out.append(track)
        return out


_RU_TRANSLIT = {
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "i", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "h", "ц": "c", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "u", "я": "a",
}


def _translit_ru(text: str) -> str:
    """Cyrillic -> Latin key used for artist matching and query variants."""
    out = []
    for ch in str(text or ""):
        low = ch.lower()
        if low in _RU_TRANSLIT:
            repl = _RU_TRANSLIT[low]
            out.append(repl.upper() if ch.isupper() and repl else repl)
        else:
            out.append(ch)
    return "".join(out)


def _artist_compact(value) -> str:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    text = "".join(ch for ch in text if not unicodedata.combining(ch))
    text = text.replace("&", " and ")
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _artist_key(value) -> str:
    raw = _artist_compact(value)
    if not raw:
        return ""
    translit = _artist_compact(_translit_ru(raw))
    # Simplified transliteration: kh->h, ts->c, yu->u, ya->a, yo->e, shch->sh.
    simplified = translit
    for old, new in (("shch", "sh"), ("kh", "h"), ("ts", "c"), ("yu", "u"), ("ya", "a"), ("yo", "e"), ("ph", "f")):
        simplified = simplified.replace(old, new)
    return re.sub(r"[^\w]+", "", simplified, flags=re.UNICODE)


def _artist_names(artist: dict) -> list[str]:
    if not isinstance(artist, dict):
        return []
    names = []
    if artist.get("name"):
        names.append(str(artist["name"]))
    for key in ("aliases", "alternativeNames", "otherNames"):
        for alias in artist.get(key) or []:
            if isinstance(alias, str):
                names.append(alias)
            elif isinstance(alias, dict):
                for field in ("name", "alias", "title"):
                    if alias.get(field):
                        names.append(str(alias[field]))
    return list(dict.fromkeys(n for n in names if str(n).strip()))


def _artist_match_score(query: str, candidate: str) -> tuple[float, str]:
    qraw = _artist_compact(query)
    craw = _artist_compact(candidate)
    if not qraw or not craw:
        return 0.0, ""
    if qraw == craw:
        return 1.0, "exact"
    qkey = _artist_key(query)
    ckey = _artist_key(candidate)
    if qkey and qkey == ckey:
        return 0.97, "translit"
    if min(len(qkey), len(ckey)) >= 4:
        ratio = difflib.SequenceMatcher(None, qkey, ckey).ratio()
        if ratio >= 0.90:
            return round(ratio, 3), "fuzzy"
    return 0.0, ""


def _match_artist(query: str, artists: list[dict]) -> dict | None:
    """Pick an artist only when match is exact/alias/translit or a clear fuzzy typo."""
    candidates = []
    for order, artist in enumerate(artists or []):
        if not isinstance(artist, dict) or artist.get("id") is None:
            continue
        canonical = str(artist.get("name") or "")
        best = (0.0, "", "")
        for name in _artist_names(artist):
            score, kind = _artist_match_score(query, name)
            if not score:
                continue
            is_alias = bool(canonical) and _artist_compact(name) != _artist_compact(canonical)
            if kind == "exact" and is_alias:
                kind = "alias"
            if score > best[0] or (score == best[0] and kind == "exact"):
                best = (score, kind, name)
        if best[0]:
            candidates.append((best[0], best[1], order, artist, best[2]))
    if not candidates:
        return None
    candidates.sort(key=lambda item: (-item[0], item[2]))
    top = candidates[0]
    if top[1] == "fuzzy":
        if top[0] < 0.90:
            return None
        rival = next(
            (item for item in candidates[1:] if str(item[3].get("id")) != str(top[3].get("id"))),
            None,
        )
        if rival is not None and rival[0] >= top[0] - 0.04:
            return None
    return {
        "artist": top[3],
        "kind": top[1],
        "score": top[0],
        "matched_name": top[4],
    }


class YandexMusicClient:
    """Yandex Music через пул RU-прокси: поиск, каталог артиста, волна и MP3."""

    name = "yandex"
    search_enabled = True

    def __init__(self, token: str, proxies: list[str] | None = None,
                 base_url: str = "https://api.music.yandex.net"):
        self.token = token
        self.base_url = base_url.rstrip("/")
        self.proxies = list(proxies or [])
        self._lock = threading.Lock()
        self._probe_lock = threading.Lock()
        self._last_probe = 0.0
        self._proxy_order = {proxy: idx for idx, proxy in enumerate(self.proxies)}
        self._state = {
            proxy: {"latency": 0.0, "fail_until": 0.0, "fails": 0, "ok": False, "checked": 0.0}
            for proxy in self.proxies
        }
        self._sessions: dict[str, requests.Session] = {}
        self._thread_local = threading.local()
        self._library_clients: dict[str | None, object] = {}
        self._resolved_urls: dict[str, tuple[str, float]] = {}
        self.headers = {
            "Accept": "application/json",
            "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/124 Mobile Safari/537.36",
            "X-Yandex-Music-Client": YANDEX_MUSIC_CLIENT,
            "Authorization": f"OAuth {token}",
        }

    def _proxy_label(self, proxy: str | None) -> str:
        if proxy is None:
            return "direct"
        return f"proxy#{self._proxy_order.get(proxy, '?')}"

    def _library_client(self, proxy: str | None):
        """Синхронный клиент yandex_music, привязанный к одному прокси."""
        with self._lock:
            client = self._library_clients.get(proxy)
        if client is not None:
            return client
        from yandex_music import Client
        from yandex_music.utils.request import Request
        request = Request(proxy_url=proxy, timeout=YANDEX_API_TIMEOUT) if proxy else Request(timeout=YANDEX_API_TIMEOUT)
        client = Client(self.token, request=request).init()
        with self._lock:
            self._library_clients[proxy] = client
        return client

    def _library_call(self, func):
        """Вызов библиотеки с ограниченным фейловером (не более 2 попыток)."""
        last_error: Exception | None = None
        candidates = self._candidate_proxies()[: min(2, YANDEX_MAX_ATTEMPTS)]
        if not candidates:
            raise ProviderError("Yandex Music library: нет доступных прокси")
        for proxy in candidates:
            started = time.monotonic()
            try:
                result = func(self._library_client(proxy))
                self._mark_ok(proxy, time.monotonic() - started)
                return result
            except Exception as exc:
                last_error = exc
                with self._lock:
                    self._library_clients.pop(proxy, None)
                self._mark_failed(proxy)
        raise ProviderError(f"Yandex Music library: все прокси недоступны ({last_error})")

    def _session(self, proxy: str | None) -> requests.Session:
        key = proxy or ""
        sessions = getattr(self._thread_local, "sessions", None)
        if sessions is None:
            sessions = {}
            self._thread_local.sessions = sessions
        session = sessions.get(key)
        if session is None:
            session = requests.Session()
            session.trust_env = False
            session.headers.update(self.headers)
            if proxy:
                session.proxies.update({"http": proxy, "https": proxy})
            sessions[key] = session
        return session

    def _probe_one(self, proxy: str | None, timeout: float) -> bool:
        started = time.monotonic()
        session = requests.Session()
        session.trust_env = False
        session.headers.update(self.headers)
        if proxy:
            session.proxies.update({"http": proxy, "https": proxy})
        try:
            resp = session.get(
                self.base_url + "/search",
                params={"text": "a", "type": "artist", "page": 0, "page-size": 1},
                timeout=(min(1.5, timeout), timeout),
                allow_redirects=True,
            )
            if resp.status_code == 451:
                self._mark_failed(proxy, 300)
                return False
            if resp.status_code >= 400:
                self._mark_failed(proxy)
                return False
            payload = resp.json()
            if not isinstance(payload, dict) or "result" not in payload:
                self._mark_failed(proxy)
                return False
            self._mark_ok(proxy, time.monotonic() - started)
            return True
        except Exception:
            self._mark_failed(proxy)
            return False
        finally:
            try:
                session.close()
            except Exception:
                pass

    def _probe_proxies(self, force: bool = False) -> None:
        if not self.proxies:
            self._last_probe = time.monotonic()
            return
        now = time.monotonic()
        if not force and self._last_probe and now - self._last_probe < YANDEX_PROBE_TTL:
            return
        with self._probe_lock:
            now = time.monotonic()
            if not force and self._last_probe and now - self._last_probe < YANDEX_PROBE_TTL:
                return
            workers = min(16, max(1, len(self.proxies)))
            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="yprobe")
            futures = {
                pool.submit(self._probe_one, proxy, YANDEX_PROXY_PROBE_TIMEOUT): proxy
                for proxy in self.proxies
            }
            # Не ждём все 15 прокси: первого(ых) живого достаточно для
            # немедленного старта запроса, остальные дообследуются в фоне.
            deadline = time.monotonic() + min(YANDEX_PROXY_PROBE_TIMEOUT, 1.6)
            need_healthy = 2 if len(self.proxies) > 1 else 1
            try:
                pending = set(futures)
                while pending:
                    left = deadline - time.monotonic()
                    if left <= 0:
                        break
                    done, pending = wait(
                        pending, timeout=left, return_when=FIRST_COMPLETED,
                    )
                    if not done:
                        break
                    for future in done:
                        try:
                            future.result()
                        except Exception:
                            pass
                    healthy_now = sum(
                        1 for p in self.proxies
                        if self._state[p]["ok"] and self._state[p]["fail_until"] <= time.time()
                    )
                    if healthy_now >= need_healthy:
                        break
                    if healthy_now >= 1:
                        # Один живой уже есть — даём совсем немного на второй.
                        deadline = min(deadline, time.monotonic() + 0.25)
            except Exception:
                pass
            finally:
                self._last_probe = time.monotonic()
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)
            healthy = sum(1 for p in self.proxies if self._state[p]["ok"] and self._state[p]["fail_until"] <= time.time())
            log.info("Yandex Music: проверено прокси %s, доступно %s", len(self.proxies), healthy)

    def _ordered_proxies(self) -> list[str]:
        now = time.time()
        with self._lock:
            ready = [
                proxy for proxy in self.proxies
                if self._state[proxy]["fail_until"] <= now
            ]
            ready.sort(key=lambda proxy: (
                self._state[proxy]["latency"] or 99.0,
                self._state[proxy]["fails"],
                self._proxy_order.get(proxy, 999),
            ))
            if ready:
                return ready
            return sorted(
                self.proxies,
                key=lambda proxy: (
                    self._state[proxy]["fail_until"],
                    self._state[proxy]["latency"] or 99.0,
                ),
            )

    def _candidate_proxies(self) -> list[str | None]:
        if not self.proxies:
            return [None] if not getattr(self, "_no_direct", False) else []
        now = time.monotonic()
        with self._lock:
            has_ready = any(
                self._state[p]["fail_until"] <= time.time()
                for p in self.proxies
            )
        if not self._last_probe or now - self._last_probe >= YANDEX_PROBE_TTL:
            self._probe_proxies()
        elif not has_ready and now - self._last_probe >= 15:
            self._probe_proxies(force=True)
        ready = [
            proxy for proxy in self._ordered_proxies()
            if self._state[proxy]["fail_until"] <= time.time()
        ]
        if not ready:
            return []
        return ready[:YANDEX_MAX_ATTEMPTS]

    def _mark_failed(self, proxy: str | None, cooldown: int | None = None) -> None:
        if not proxy:
            return
        with self._lock:
            state = self._state[proxy]
            state["fails"] += 1
            state["ok"] = False
            state["fail_until"] = time.time() + (cooldown or YANDEX_PROXY_COOLDOWN)

    def download_proxy(self) -> str | None:
        candidates = self._candidate_proxies()
        for proxy in candidates:
            if proxy:
                return proxy
        return None

    def _mark_ok(self, proxy: str | None, elapsed: float) -> None:
        if not proxy:
            return
        with self._lock:
            state = self._state[proxy]
            state["latency"] = elapsed if not state["latency"] else state["latency"] * 0.7 + elapsed * 0.3
            state["fails"] = 0
            state["ok"] = True
            state["checked"] = time.time()
            state["fail_until"] = 0.0

    def _get(self, url: str, params: dict | None = None, timeout: float | None = None,
             deadline: float | None = None):
        candidates = self._candidate_proxies()
        if not candidates:
            raise ProviderError("Yandex Music: нет доступных прокси")
        last_error: Exception | None = None
        read_timeout = float(timeout or YANDEX_API_TIMEOUT)
        for proxy in candidates:
            budget = read_timeout
            if deadline is not None:
                left = deadline - time.monotonic()
                if left <= 0.15:
                    last_error = TimeoutError("Yandex Music: бюджет запроса исчерпан")
                    break
                budget = min(read_timeout, max(0.25, left))
            started = time.monotonic()
            try:
                response = self._session(proxy).get(
                    url,
                    params=params,
                    timeout=(min(YANDEX_CONNECT_TIMEOUT, budget), budget),
                    allow_redirects=True,
                )
                if response.status_code == 451:
                    self._mark_failed(proxy, 300)
                    last_error = ProviderError("Yandex Music: регион недоступен")
                    continue
                if response.status_code in (401, 403):
                    self._mark_failed(proxy, 60)
                    last_error = ProviderError(f"Yandex Music: HTTP {response.status_code}")
                    continue
                if 400 <= response.status_code < 500:
                    raise ProviderError(f"Yandex Music: HTTP {response.status_code}")
                if response.status_code >= 500:
                    self._mark_failed(proxy)
                    last_error = ProviderError(f"Yandex Music: HTTP {response.status_code}")
                    continue
                response.raise_for_status()
                self._mark_ok(proxy, time.monotonic() - started)
                return response
            except ProviderError:
                raise
            except Exception as e:
                last_error = e
                self._mark_failed(proxy)
        raise ProviderError(f"Yandex Music: все прокси недоступны ({last_error})") from last_error

    def _request(self, path: str, params: dict | None = None, timeout: float | None = None,
                 deadline: float | None = None):
        response = self._get(self.base_url + path, params=params, timeout=timeout, deadline=deadline)
        try:
            return response.json()
        except ValueError as e:
            raise ProviderError(f"Yandex Music: некорректный JSON: {e}") from e

    def _artist_variants(self, query: str) -> list[str]:
        raw = str(query or "").strip()
        if not raw:
            return []
        variants = [raw]
        has_cyr = bool(re.search(r"[а-яё]", raw, re.I))
        if has_cyr:
            translit = _translit_ru(raw)
            if _artist_compact(translit) != _artist_compact(raw):
                variants.append(translit)
        return list(dict.fromkeys(v for v in variants if v))[:2]

    def _resolve_artist(self, query: str, deadline: float | None = None) -> dict | None:
        variants = self._artist_variants(query)
        if not variants:
            return None

        def lookup(variant: str):
            try:
                return variant, self._request("/search", {
                    "text": variant,
                    "type": "artist",
                    "page": 0,
                    "page-size": 10,
                }, deadline=deadline)
            except Exception as exc:
                log.info("Yandex artist lookup failed (%s): %s", variant[:40], exc)
                return variant, None

        seen_ids: set[str] = set()
        rows: list[dict] = []

        def add_payload(payload) -> dict | None:
            if not payload:
                return None
            result = payload.get("result") or {}
            artist_rows = (((result.get("artists") or {}).get("results")) or [])
            for row in artist_rows:
                if not isinstance(row, dict) or row.get("id") is None:
                    continue
                rid = str(row.get("id"))
                if rid in seen_ids:
                    continue
                seen_ids.add(rid)
                rows.append(row)
            if not rows:
                return None
            return _match_artist(query, rows)

        if len(variants) == 1:
            _variant, payload = lookup(variants[0])
            return add_payload(payload)

        pool = ThreadPoolExecutor(max_workers=len(variants), thread_name_prefix="yartist")
        pending = [pool.submit(lookup, v) for v in variants]
        try:
            timeout = max(0.3, (deadline - time.monotonic()) if deadline else 5.0)
            try:
                for future in as_completed(pending, timeout=timeout):
                    try:
                        _variant, payload = future.result()
                    except Exception:
                        continue
                    match = add_payload(payload)
                    if match is not None:
                        return match
            except Exception:
                pass
            return _match_artist(query, rows) if rows else None
        finally:
            try:
                pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                pool.shutdown(wait=False)

    @staticmethod
    def _extract_track_rows(payload: dict) -> tuple[list[dict], int, dict]:
        """Поддерживает и /artists/{id}/tracks (result.tracks=[]), и /search (result.tracks.results=[])."""
        result = (payload or {}).get("result") or {}
        container = result.get("tracks")
        source = container
        pager = result.get("pager") or {}
        nested_total = 0
        if isinstance(container, dict):
            source = container.get("results") or container.get("items") or []
            pager = container.get("pager") or result.get("pager") or pager
            nested_total = container.get("total") or 0
        raw_items = list(source or []) if isinstance(source, (list, tuple)) else []
        # Иногда /search кладёт единственный лучший трек в result.best.result.
        best = result.get("best")
        if isinstance(best, dict) and isinstance(best.get("result"), dict):
            best_track = best["result"]
            if best_track.get("id") and not any(str(x.get("id") if isinstance(x, dict) else "") == str(best_track.get("id")) for x in raw_items):
                raw_items.insert(0, best_track)
        rows = []
        seen = set()
        for item in raw_items:
            raw = item.get("track") if isinstance(item, dict) and isinstance(item.get("track"), dict) else item
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            rid = str(raw.get("id"))
            if rid in seen:
                continue
            seen.add(rid)
            rows.append(raw)
        try:
            total = int(
                pager.get("total") or nested_total or result.get("total")
                or (container.get("total") if isinstance(container, dict) else 0)
                or len(rows)
            )
        except (TypeError, ValueError):
            total = len(rows)
        return rows, total, pager

    def _fetch_artist_catalog(self, artist_id: str, budget: float,
                              max_pages: int) -> dict:
        started = time.monotonic()
        deadline = started + max(0.5, budget)
        page_size = YANDEX_CATALOG_PAGE_SIZE
        first = self._request(
            f"/artists/{artist_id}/tracks",
            {"page": 0, "page-size": page_size},
            timeout=max(2.0, min(YANDEX_API_TIMEOUT, deadline - time.monotonic())),
            deadline=deadline,
        )
        first_rows, total, _pager = self._extract_track_rows(first)
        if total <= 0 and len(first_rows) >= page_size:
            total = len(first_rows) + page_size
        expected_pages = max(1, (total + page_size - 1) // page_size) if total else 1
        pages_to_load = min(expected_pages, max_pages)
        collected: list[dict] = []
        seen_ids: set[str] = set()
        loaded_pages: set[int] = set()
        errors: list[str] = []

        def add_rows(rows: list[dict]) -> None:
            for row in rows:
                tid = str(row.get("id") or "")
                if not tid or tid in seen_ids:
                    continue
                seen_ids.add(tid)
                collected.append(row)

        add_rows(first_rows)
        loaded_pages.add(0)
        remaining = list(range(1, pages_to_load))
        if remaining:
            def fetch_page(page: int) -> tuple[int, dict]:
                left = max(0.5, deadline - time.monotonic())
                payload = self._request(
                    f"/artists/{artist_id}/tracks",
                    {"page": page, "page-size": page_size},
                    timeout=max(1.5, min(YANDEX_API_TIMEOUT, left)),
                    deadline=deadline,
                )
                return page, payload

            pool = ThreadPoolExecutor(max_workers=min(8, len(remaining)), thread_name_prefix="ycat")
            futures = {pool.submit(fetch_page, page): page for page in remaining}
            try:
                wait_for = max(0.05, deadline - time.monotonic())
                for future in as_completed(futures, timeout=wait_for):
                    page = futures[future]
                    try:
                        _, payload = future.result()
                    except Exception as exc:
                        errors.append(str(exc))
                        log.info("Yandex catalog page %s failed: %s", page, exc)
                        continue
                    rows, _page_total, _ = self._extract_track_rows(payload)
                    add_rows(rows)
                    loaded_pages.add(page)
            except Exception:
                errors.append("catalog deadline exceeded")
            finally:
                try:
                    pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    pool.shutdown(wait=False)

        complete = bool(total) and len(loaded_pages) >= expected_pages and not errors
        if not total:
            complete = bool(loaded_pages) and not errors and len(first_rows) < page_size
        limited_reason = ""
        if expected_pages > max_pages:
            limited_reason = "page_cap"
        elif not complete:
            limited_reason = "deadline" if any("deadline" in e or "timed out" in e.lower() or "бюджет" in e.lower() for e in errors) else "partial_fetch"
        return {
            "tracks": collected,
            "total": int(total or len(collected)),
            "fetched": len(collected),
            "complete": complete,
            "pages_loaded": len(loaded_pages),
            "pages_expected": expected_pages,
            "pages_requested": min(expected_pages, max_pages),
            "limited_reason": limited_reason or None,
        }

    def _search_general(self, query: str, limit: int) -> list[dict]:
        target = max(1, min(limit, 50))
        payload = self._request("/search", {
            "text": query,
            "type": "track",
            "page": 0,
            "page-size": target,
        })
        rows, _total, _pager = self._extract_track_rows(payload)
        out: list[dict] = []
        seen: set[str] = set()
        for raw in rows:
            track = self._normalize(raw)
            if not track or not track.get("playable"):
                continue
            tid = str(track.get("id") or "")
            if tid in seen:
                continue
            seen.add(tid)
            out.append(track)
        return out

    def search_detailed(self, query: str, limit: int = 10) -> dict:
        """REST-only search. Returns tracks plus artist catalog metadata."""
        target = max(1, min(int(limit or 10), 1000))
        meta: dict = {"kind": "tracks", "artist": None}
        started = time.monotonic()
        hard_deadline = started + max(1.0, ORGANISM_HARD_DEADLINE - 0.25)
        general_pool = ThreadPoolExecutor(max_workers=1, thread_name_prefix="ygen")
        general_future = general_pool.submit(self._search_general, query, target)
        def _ignore_general_result(fut):
            if not fut.cancelled():
                try:
                    fut.exception()
                except Exception:
                    pass
        general_future.add_done_callback(_ignore_general_result)
        match = None
        try:
            match = self._resolve_artist(query, deadline=hard_deadline)
        except Exception as exc:
            log.info("Yandex artist resolve failed: %s", exc)
        if match is not None:
            artist = match["artist"]
            artist_id = str(artist["id"])
            artist_name = _clean_text(artist.get("name") or query)
            try:
                catalog = self._fetch_artist_catalog(
                    artist_id,
                    budget=min(YANDEX_CATALOG_BUDGET, max(0.8, hard_deadline - time.monotonic())),
                    max_pages=YANDEX_CATALOG_MAX_PAGES,
                )
            except Exception as exc:
                log.info("Yandex artist catalog fetch failed: %s", exc)
                catalog = {
                    "tracks": [], "total": 0, "fetched": 0, "complete": False,
                    "pages_loaded": 0, "pages_expected": 0,
                    "limited_reason": "catalog_error",
                }
            tracks: list[dict] = []
            seen: set[str] = set()
            for idx, raw in enumerate(catalog.get("tracks") or []):
                track = self._normalize(raw)
                if not track or not track.get("playable"):
                    continue
                tid = str(track.get("id") or "")
                if not tid or tid in seen:
                    continue
                seen.add(tid)
                track["_artist_catalog"] = True
                track["_artist_id"] = artist_id
                track["_artist_catalog_rank"] = idx
                tracks.append(track)
            artist_meta = {
                "id": artist_id,
                "name": artist_name,
                "aliases": _artist_names(artist)[:12],
                "query": query,
                "match": match.get("kind") or "exact",
                "matched_name": match.get("matched_name") or artist_name,
                "catalog_total": int(catalog.get("total") or 0),
                "catalog_fetched": int(catalog.get("fetched") or 0),
                "catalog_returned": min(len(tracks), target),
                "catalog_complete": bool(catalog.get("complete")),
                "limited_reason": catalog.get("limited_reason") or None,
                "pages_loaded": int(catalog.get("pages_loaded") or 0),
                "pages_expected": int(catalog.get("pages_expected") or 0),
                "pages_requested": int(catalog.get("pages_requested") or 0),
            }
            if tracks:
                log.info(
                    "Yandex artist %s (%s): fetched=%s total=%s complete=%s pages=%s/%s in %.2fs",
                    artist_name[:50], artist_id, artist_meta["catalog_fetched"],
                    artist_meta["catalog_total"], artist_meta["catalog_complete"],
                    artist_meta["pages_loaded"], artist_meta["pages_expected"],
                    time.monotonic() - started,
                )
                meta = {"kind": "artist", "artist": artist_meta}
                try:
                    general_pool.shutdown(wait=False, cancel_futures=True)
                except TypeError:
                    general_pool.shutdown(wait=False)
                return {"tracks": tracks[:target], "meta": meta}
            meta = {"kind": "tracks", "artist": artist_meta}

        try:
            left = max(0.5, hard_deadline - time.monotonic())
            tracks = general_future.result(timeout=left)
        except Exception as exc:
            log.info("Yandex track search failed: %s", exc)
            tracks = []
        finally:
            try:
                general_pool.shutdown(wait=False, cancel_futures=True)
            except TypeError:
                general_pool.shutdown(wait=False)
        log.info(
            "Yandex track search %r: %s results in %.2fs",
            query[:60], len(tracks), time.monotonic() - started,
        )
        return {"tracks": tracks, "meta": meta}

    def search(self, query: str, limit: int = 10) -> list[dict]:
        return self.search_detailed(query, limit).get("tracks") or []

    def _normalize_library_track(self, raw) -> dict | None:
        """Track из yandex_music -> единый dict бота."""
        try:
            track_id = getattr(raw, "id", None)
            if not track_id:
                return None
            artists = [
                _clean_text(getattr(artist, "name", "") or "")
                for artist in (getattr(raw, "artists", None) or [])
            ]
            albums = getattr(raw, "albums", None) or []
            album = albums[0] if albums else None
            cover = getattr(album, "cover_uri", None) if album else None
            if not cover:
                cover = getattr(raw, "cover_uri", None)
            if cover and not str(cover).startswith("http"):
                cover = "https://" + str(cover).replace("%%", "600x600")
            artwork = {}
            if cover:
                artwork = {"150x150": cover, "480x480": cover, "1000x1000": cover}
            duration_ms = int(getattr(raw, "duration_ms", 0) or 0)
            album_id = getattr(album, "id", "") if album else ""
            album_title = _clean_text(getattr(album, "title", "") or "") if album else ""
            genre = getattr(album, "genre", None) if album else None
            track = _base_track("yandex", track_id)
            track.update({
                "title": _clean_text(getattr(raw, "title", "") or "?"),
                "artist": ", ".join(dict.fromkeys(a for a in artists if a)) or "—",
                "album": album_title or None,
                "album_id": str(album_id or ""),
                "year": getattr(album, "year", None) if album else None,
                "genre": str(genre or "").strip().lower() or None,
                "version": _clean_text(getattr(raw, "version", "") or "") or None,
                "duration_ms": duration_ms,
                "artwork": artwork,
                "stream_url": None,
                "download_url": None,
                "permalink": f"https://music.yandex.ru/track/{track_id}",
                "playable": bool(getattr(raw, "available", True)) and duration_ms >= 45000,
                "preview": False,
                "ext": "mp3",
            })
            return track
        except Exception as exc:
            log.info("Yandex library normalize failed: %s", exc)
            return None

    def _rotor(self, station: str, limit: int = 10) -> list[dict]:
        payload = self._request(
            f"/rotor/station/{station}/tracks",
            {"settings2": "true"},
        )
        sequence = (payload.get("result") or {}).get("sequence") or []
        out: list[dict] = []
        seen: set[str] = set()
        for item in sequence:
            raw = item.get("track") if isinstance(item, dict) else None
            if not isinstance(raw, dict) or not raw.get("id"):
                continue
            track_id = str(raw.get("id"))
            if track_id in seen:
                continue
            seen.add(track_id)
            track = self._normalize(raw)
            if track and track["playable"]:
                out.append(track)
            if len(out) >= limit:
                break
        return out

    def wave(self, limit: int = 10) -> list[dict]:
        return self._rotor("user:onyourwave", limit)

    def wave_genre(self, genre: str, limit: int = 10) -> list[dict]:
        raw = str(genre or "").lower()
        parts = [p for p in re.split(r"[^a-z0-9]+", raw) if p]
        candidates: list[str] = []
        cleaned = re.sub(r"[^a-z0-9_-]+", "", raw)
        if cleaned:
            candidates.append(cleaned)
        if len(parts) > 1:
            for candidate in ("-".join(parts), parts[0], parts[-1]):
                if candidate and candidate not in candidates:
                    candidates.append(candidate)
        elif parts:
            candidates.append(parts[0])
        compact = re.sub(r"[^a-z0-9]+", "", raw)
        if compact and compact not in candidates:
            candidates.append(compact)
        # Yandex-жанры в метаданных часто приходят как "hip-hop/rap", "r&b",
        # "electronic/dance" — сводим их к известным slug'ам станций.
        inferred: list[str] = []
        if "hip" in compact and "hop" in compact or "хип" in raw:
            inferred.extend(("hip-hop", "hiphop", "rap"))
        if "rap" in compact or "рэп" in raw:
            inferred.append("rap")
        if "rnb" in compact or "r-n-b" in raw or "r&b" in raw or "rb" == compact:
            inferred.extend(("rnb", "r-n-b"))
        if any(x in compact for x in ("electronic", "electro", "edm")) or "dance" in compact or "электро" in raw:
            inferred.extend(("electronic", "electro", "dance"))
        if any(x in compact for x in ("rock", "metal", "punk", "indie", "pop", "jazz", "classical", "folk", "reggae", "country", "blues", "soul", "funk")):
            for word in ("rock", "metal", "punk", "indie", "pop", "jazz", "classical", "folk", "reggae", "country", "blues", "soul", "funk"):
                if word in compact:
                    inferred.append(word)
        for candidate in inferred:
            if candidate and candidate not in candidates:
                candidates.append(candidate)
        if inferred:
            # Сначала пробуем осмысленные жанровые slug'и, потом обрезанные
            # варианты вроде "rb"/"r"/"b" из составных названий.
            preferred = [c for c in inferred if c in candidates]
            candidates = list(dict.fromkeys(
                preferred + [c for c in candidates if c not in preferred]
            ))
        aliases = {
            "hip-hop": ("hiphop", "rap"),
            "hiphop": ("hip-hop", "rap"),
            "rap": ("hip-hop", "hiphop"),
            "rnb": ("r-n-b",),
            "r-n-b": ("rnb",),
            "r&b": ("rnb", "r-n-b"),
            "electronic": ("electro", "dance"),
            "electro": ("electronic", "dance"),
            "dance": ("electronic", "electro"),
        }
        for base in list(candidates):
            for alias in aliases.get(base, ()):
                if alias not in candidates:
                    candidates.append(alias)
        if not candidates:
            return []
        last_error = None
        for slug in candidates[:6]:
            try:
                return self._rotor(f"genre:{slug}", limit)
            except Exception as exc:
                last_error = exc
                log.info("Yandex wave_genre %s failed (%s)", slug, exc)
        if last_error:
            raise last_error
        return []

    def suggest(self, query: str, limit: int = 8) -> list[str]:
        payload = self._request("/search", {
            "text": query,
            "type": "all",
            "page": 0,
            "page-size": max(3, min(limit, 12)),
        })
        result = payload.get("result") or {}
        items: list[str] = []

        def add(value) -> None:
            text = _clean_text(value)
            if text and text.lower() not in {x.lower() for x in items}:
                items.append(text)

        best = result.get("best") or {}
        best_item = best.get("result") if isinstance(best, dict) else None
        if isinstance(best_item, dict):
            add(best_item.get("title"))
            for artist in best_item.get("artists") or []:
                add(artist.get("name"))

        for section in ("artists", "tracks", "albums"):
            for raw in ((result.get(section) or {}).get("results") or []):
                if not isinstance(raw, dict):
                    continue
                add(raw.get("name") if section == "artists" else raw.get("title"))
                for artist in raw.get("artists") or []:
                    add(artist.get("name"))
                if len(items) >= limit:
                    return items[:limit]
        return items[:limit]

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        payload = self._request(f"/tracks/{track_id}")
        raw = payload.get("result")
        if isinstance(raw, list):
            raw = raw[0] if raw else None
        if not isinstance(raw, dict):
            return None
        track = self._normalize(raw)
        return track if track and track["playable"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("Yandex Music get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def _resolve_stream_rest(self, track_id: str) -> str | None:
        try:
            payload = self._request(f"/tracks/{track_id}/download-info")
        except Exception as e:
            log.info("Yandex Music download-info failed: %s", e)
            return None
        items = payload.get("result") or []
        mp3 = [x for x in items if isinstance(x, dict) and x.get("codec") == "mp3"]
        full = [x for x in mp3 if not x.get("preview")]
        chosen = full or mp3
        if not chosen:
            return None
        best = max(chosen, key=lambda x: int(x.get("bitrateInKbps") or 0))
        info_url = best.get("downloadInfoUrl")
        if not info_url:
            return None
        try:
            response = self._get(info_url, timeout=YANDEX_API_TIMEOUT)
            root = ET.fromstring(response.text)
            host = root.findtext("host")
            path = root.findtext("path")
            ts = root.findtext("ts")
            signature = root.findtext("s")
            if not host or not path or not signature:
                return None
            sign = hashlib.md5(
                ("XGRlBW9FXlekgbPrRHuSiA" + path[1:] + signature).encode()
            ).hexdigest()
            return f"https://{host}/get-mp3/{sign}/{ts}{path}"
        except Exception as e:
            log.info("Yandex Music stream resolve failed: %s", e)
            return None

    def invalidate_stream_url(self, track_id: str) -> None:
        with self._lock:
            self._resolved_urls.pop(str(track_id or ""), None)

    def resolve_stream(self, track: dict, force: bool = False) -> str | None:
        track_id = str(track.get("id") or "")
        if not track_id:
            return None
        now = time.monotonic()
        if not force:
            with self._lock:
                cached = self._resolved_urls.get(track_id)
            if cached and now - cached[1] < 1800:
                return cached[0]
        # REST-first: библиотека yandex_music инициализируется медленно и не
        # должна добавлять секунды к каждому скачиванию.
        direct = self._resolve_stream_rest(track_id)
        if direct:
            with self._lock:
                self._resolved_urls[track_id] = (direct, time.monotonic())
            return direct
        try:
            def run(client):
                items = client.tracks([track_id]) or []
                if not items:
                    return None
                infos = items[0].get_download_info(get_direct_links=True) or []
                mp3 = [
                    info for info in infos
                    if getattr(info, "codec", "") == "mp3"
                    and not getattr(info, "preview", False)
                    and getattr(info, "direct_link", None)
                ]
                if not mp3:
                    return None
                best = max(mp3, key=lambda info: int(getattr(info, "bitrate_in_kbps", 0) or 0))
                return str(best.direct_link)
            direct = self._library_call(run)
            if direct:
                with self._lock:
                    self._resolved_urls[track_id] = (direct, time.monotonic())
                return direct
        except Exception as exc:
            log.info("Yandex library resolve failed: %s", exc)
        return None

    def open_audio(self, url: str, range_header: str | None = None):
        """Открывает поток MP3 через RU-прокси, поддерживая Range и фейловер."""
        candidates = self._candidate_proxies()[: min(2, YANDEX_MAX_ATTEMPTS)]
        if not candidates and not self.proxies:
            candidates = [None]
        if not candidates:
            raise ProviderError("Yandex Music: нет доступных прокси для аудио")
        headers = {"Accept": "*/*", "User-Agent": self.headers["User-Agent"]}
        if range_header:
            headers["Range"] = range_header
        last_error: Exception | None = None
        read_timeout = max(30.0, HTTP_DOWNLOAD_TIMEOUT)
        for proxy in candidates:
            session = requests.Session()
            session.trust_env = False
            session.headers.update(headers)
            if proxy:
                session.proxies.update({"http": proxy, "https": proxy})
            try:
                response = session.get(
                    url, stream=True,
                    timeout=(min(YANDEX_CONNECT_TIMEOUT, 5.0), read_timeout),
                    allow_redirects=True,
                )
                if response.status_code >= 400:
                    status = response.status_code
                    response.close()
                    if status in (403, 451):
                        self._mark_failed(proxy, 120)
                    elif status >= 500:
                        self._mark_failed(proxy)
                    raise ProviderError(f"Yandex Music: audio HTTP {status}")
                self._mark_ok(proxy, 0.0)
                return response
            except Exception as exc:
                last_error = exc
                self._mark_failed(proxy)
        raise ProviderError(f"Yandex Music: audio недоступно ({last_error})") from last_error

    def _normalize(self, raw: dict) -> dict | None:
        if not isinstance(raw, dict) or not raw.get("id"):
            return None
        artists = [_clean_text(a.get("name")) for a in raw.get("artists") or [] if a.get("name")]
        album = (raw.get("albums") or [{}])[0] if raw.get("albums") else {}
        cover = album.get("coverUri") or album.get("cover_uri") or raw.get("coverUri") or raw.get("cover_uri") or ""
        if cover and not cover.startswith("http"):
            cover = "https://" + cover.replace("%%", "600x600")
        artwork = {}
        if cover:
            artwork = {"150x150": cover, "480x480": cover, "1000x1000": cover}
        duration_ms = int(raw.get("durationMs") or raw.get("duration_ms") or 0)
        year = album.get("year")
        track = _base_track("yandex", raw.get("id"))
        track.update({
            "title": _clean_text(raw.get("title") or "?"),
            "artist": ", ".join(dict.fromkeys(a for a in artists if a)) or "—",
            "album": _clean_text(album.get("title") or "") or None,
            "album_id": str(album.get("id") or ""),
            "year": year,
            "genre": str(album.get("genre") or "").strip().lower() or None,
            "version": _clean_text(raw.get("version") or "") or None,
            "duration_ms": duration_ms,
            "artwork": artwork,
            "stream_url": None,
            "download_url": None,
            "permalink": f"https://music.yandex.ru/track/{raw.get('id')}",
            "playable": bool(raw.get("available", True)) and duration_ms >= 45000,
            "preview": False,
            "ext": "mp3",
        })
        return track


class VkClient:
    """VK music provider using the vkpymusic Service API."""

    name = "vk"

    def __init__(self, token: str, user_agent: str = VK_USER_AGENT):
        from vkpymusic import Service
        self.service = Service(user_agent, token)

    def _normalize(self, song) -> dict:
        raw = song.to_dict() if hasattr(song, "to_dict") else vars(song)
        owner = str(raw.get("owner_id") or "")
        native = str(raw.get("track_id") or raw.get("id") or "")
        key_id = f"{owner}_{native}" if owner and native else native
        url = str(raw.get("url") or "")
        track = _base_track("vk", key_id)
        track.update({
            "title": _clean_text(raw.get("title") or "?"),
            "artist": _clean_text(raw.get("artist") or "—"),
            "album": None,
            "album_id": "",
            "year": None,
            "genre": None,
            "duration_ms": int(raw.get("duration") or 0) * 1000,
            "artwork": {},
            "stream_url": url or None,
            "download_url": url or None,
            "permalink": f"https://vk.com/audio{key_id}" if key_id else None,
            "playable": bool(url) and bool(key_id),
            "preview": False,
            "ext": "m3u8" if ".m3u8" in url.lower() else "mp3",
        })
        return track

    def search(self, query: str, limit: int = 10) -> list[dict]:
        songs = self.service.search_songs_by_text(query, count=max(1, min(limit, 50)))
        out = []
        for song in songs or []:
            try:
                track = self._normalize(song)
                if track["playable"]:
                    out.append(track)
            except Exception:
                log.debug("VK: пропущен некорректный результат", exc_info=True)
        return out

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        songs = self.service.get_songs_by_id([str(track_id)])
        if not songs:
            return None
        track = self._normalize(songs[0])
        return track if track["playable"] else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        ids = [str(x) for x in track_ids if x]
        if not ids:
            return []
        try:
            songs = self.service.get_songs_by_id(ids)
        except Exception as e:
            log.info("VK get_tracks failed: %s", e)
            return []
        found = {}
        for song in songs or []:
            try:
                track = self._normalize(song)
                if track["playable"]:
                    found[track["id"]] = track
            except Exception:
                continue
        return [found[key] for key in ids if key in found]

    def resolve_stream(self, track: dict) -> str | None:
        try:
            fresh = self.get_track(str(track.get("id") or ""))
        except Exception as e:
            log.info("VK resolve_stream failed: %s", e)
            fresh = None
        if fresh:
            return fresh.get("download_url") or fresh.get("stream_url")
        return track.get("download_url") or track.get("stream_url")


class YouTubeClient:
    """YouTube Music через yt-dlp + резервный YouTube-поиск «Official audio»/«audio»."""

    name = "youtube"

    def __init__(self, binary: str = YTDLP_BIN):
        self.binary = binary

    def _run(self, args: list[str], timeout: int = 90) -> str:
        if shutil.which(self.binary) is None:
            raise ProviderError("yt-dlp не установлен")
        proc = subprocess.run(
            [self.binary, "--no-warnings", "--ignore-errors", *args],
            capture_output=True,
            text=True,
            timeout=timeout,
        )
        return proc.stdout

    def _lines(self, out: str) -> list[dict]:
        tracks: list[dict] = []
        for line in out.splitlines():
            parts = line.split("\t", 3)
            if len(parts) < 2 or not parts[0]:
                continue
            video_id = parts[0].strip()
            if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id):
                continue
            tracks.append(self._normalize(
                video_id, parts[1],
                parts[2] if len(parts) > 2 else "",
                parts[3] if len(parts) > 3 else "",
            ))
        return [t for t in tracks if t["playable"]]

    def _search_music(self, query: str, count: int) -> list[dict]:
        out = self._run([
            "--flat-playlist",
            "--print", "%(id)s\t%(title)s\t%(duration)s\t%(uploader)s",
            f"https://music.youtube.com/search?q={quote(query)}",
        ], timeout=60)
        return self._lines(out)

    def _search_youtube(self, query: str, count: int, suffix: str) -> list[dict]:
        out = self._run([
            "--flat-playlist",
            "--print", "%(id)s\t%(title)s\t%(duration)s\t%(uploader)s",
            f"ytsearch{count}:{query} {suffix}",
        ], timeout=60)
        tracks = self._lines(out)
        needle = suffix.lower()
        return [t for t in tracks if needle in str(t.get("title") or "").lower()]

    def _search_plain(self, query: str, count: int) -> list[dict]:
        out = self._run([
            "--flat-playlist",
            "--print", "%(id)s\t%(title)s\t%(duration)s\t%(uploader)s",
            f"ytsearch{count}:{query}",
        ], timeout=60)
        return self._lines(out)

    def _collect_renderers(self, data, count: int) -> list[dict]:
        tracks: list[dict] = []
        seen: set[str] = set()

        def walk(node) -> None:
            if isinstance(node, dict):
                vr = node.get("videoRenderer")
                if isinstance(vr, dict):
                    vid = vr.get("videoId")
                    if (
                        isinstance(vid, str)
                        and re.fullmatch(r"[A-Za-z0-9_-]{11}", vid)
                        and vid not in seen
                    ):
                        seen.add(vid)
                        title = _runs_text(vr.get("title"))
                        length = _runs_text(vr.get("lengthText"))
                        owner = _runs_text(vr.get("ownerText")) or _runs_text(
                            vr.get("longBylineText")
                        )
                        seconds = _parse_duration_ms(length) // 1000
                        tracks.append(self._normalize(vid, title, seconds, owner))
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(data)
        return [t for t in tracks if t.get("playable")][:count]

    def _search_api(self, query: str, count: int) -> list[dict]:
        """Быстрый поиск через внутренний JSON API YouTube."""
        url = (
            "https://www.youtube.com/youtubei/v1/search"
            "?key=AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8"
        )
        body = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": "2.20240101.00.00",
                    "hl": "en",
                    "gl": "US",
                }
            },
            "query": query,
        }
        headers = {
            "Content-Type": "application/json",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "X-YouTube-Client-Name": "1",
            "X-YouTube-Client-Version": "2.20240101.00.00",
        }
        resp = requests.post(url, json=body, headers=headers, timeout=6)
        resp.raise_for_status()
        return self._collect_renderers(resp.json(), count)

    def _search_html(self, query: str, count: int) -> list[dict]:
        """Резервный поиск через HTML-страницу YouTube (без yt-dlp)."""
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
            "Accept-Language": "en-US,en;q=0.9",
        }
        resp = requests.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            headers=headers,
            timeout=6,
        )
        resp.raise_for_status()
        marker = "ytInitialData = "
        idx = resp.text.find(marker)
        if idx < 0:
            return []
        data, _ = json.JSONDecoder().raw_decode(resp.text[idx + len(marker):])
        return self._collect_renderers(data, count)

    def search(self, query: str, limit: int = 10) -> list[dict]:
        count = max(1, min(limit, 10))
        for method in (self._search_api, self._search_html):
            try:
                fast = method(query, count)
                if fast:
                    return fast
            except Exception as e:
                log.info("YouTube %s failed: %s", method.__name__, e)
        from concurrent.futures import ThreadPoolExecutor

        buckets: dict[str, list[dict]] = {
            "music": [], "official": [], "audio": [], "plain": [],
        }
        with ThreadPoolExecutor(max_workers=3) as pool:
            jobs = {
                "music": pool.submit(self._search_music, query, count),
                "official": pool.submit(self._search_youtube, query, count, "Official audio"),
                "audio": pool.submit(self._search_youtube, query, count, "audio"),
            }
            for name, job in jobs.items():
                try:
                    buckets[name] = job.result(timeout=75)
                except Exception as e:
                    log.info("YouTube %s search failed: %s", name, e)

        out: list[dict] = []
        seen: set[str] = set()
        for bucket in (buckets["official"], buckets["music"], buckets["audio"]):
            for track in bucket:
                if track["id"] in seen:
                    continue
                seen.add(track["id"])
                out.append(track)
        if not out:
            try:
                buckets["plain"] = self._search_plain(query, count)
            except Exception as e:
                log.info("YouTube plain search failed: %s", e)
            for track in buckets["plain"]:
                if track["id"] in seen:
                    continue
                seen.add(track["id"])
                out.append(track)
        return out

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        out = self._run([
            "--skip-download",
            "--print", "%(id)s\t%(title)s\t%(duration)s\t%(uploader)s",
            f"https://www.youtube.com/watch?v={track_id}",
        ], timeout=120)
        for line in out.splitlines():
            parts = line.split("\t", 3)
            if len(parts) >= 2 and parts[0] == track_id:
                track = self._normalize(
                    parts[0], parts[1],
                    parts[2] if len(parts) > 2 else "",
                    parts[3] if len(parts) > 3 else "",
                )
                return track if track["playable"] else None
        return None

    def get_track_for_row(self, track_id: str, row: dict) -> dict | None:
        if not track_id:
            return None
        title = _clean_text(row.get("title") or "?")
        artist = _clean_text(row.get("artist") or "")
        duration_ms = int(row.get("duration_ms") or 0)
        track = self._normalize(track_id, title, duration_ms / 1000 if duration_ms else 0, artist)
        track["title"] = title
        track["artist"] = artist or track.get("artist") or "YouTube Music"
        track["duration_ms"] = duration_ms or track.get("duration_ms") or 0
        return track

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("YouTube get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        track_id = track.get("id")
        return f"https://www.youtube.com/watch?v={track_id}" if track_id else None

    def direct_audio_url(self, track_id: str) -> str | None:
        """Прямая аудио-ссылка googlevideo через yt-dlp -g (для стрима без конвертации)."""
        if not track_id:
            return None
        try:
            proc = subprocess.run(
                [self.binary, "--no-warnings", "--no-playlist",
                 "-f", "bestaudio/best", "-g",
                 f"https://www.youtube.com/watch?v={track_id}"],
                capture_output=True, text=True, timeout=60,
            )
        except Exception as e:
            log.info("YouTube -g failed: %s", e)
            return None
        for line in (proc.stdout or "").splitlines():
            line = line.strip()
            if line.startswith("http"):
                return line
        return None

    def open_audio(self, url: str, range_header: str | None = None):
        """Проксирует googlevideo-поток с поддержкой Range."""
        headers = {
            "Accept": "*/*",
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"
            ),
        }
        if range_header:
            headers["Range"] = range_header
        response = requests.get(
            url, headers=headers, stream=True,
            timeout=(5, 60), allow_redirects=True,
        )
        if response.status_code >= 400:
            response.close()
            raise ProviderError(f"YouTube: audio HTTP {response.status_code}")
        return response

    def _normalize(self, video_id: str, title: str, duration, uploader: str) -> dict:
        track = _base_track("youtube", video_id)
        try:
            seconds = int(float(duration))
        except (TypeError, ValueError):
            seconds = 0
        title = _clean_text(title or "?")
        artist = _clean_text(uploader or "")
        parts = re.split(r"\s*[-–—]\s+", title, maxsplit=1)
        if len(parts) == 2:
            left, right = parts[0].strip(), parts[1].strip()
            if left and right and len(left) <= 40 and not left.lower().startswith(
                ("official", "audio", "music", "video")
            ):
                artist, title = left, right
        if not artist or artist.upper() == "NA":
            artist = "YouTube Music"
        watch = f"https://www.youtube.com/watch?v={video_id}"
        track.update({
            "title": title,
            "artist": artist,
            "album": None,
            "album_id": "",
            "year": None,
            "genre": None,
            "duration_ms": seconds * 1000,
            "artwork": {
                "150x150": f"https://i.ytimg.com/vi/{video_id}/default.jpg",
                "480x480": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
                "1000x1000": f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
            },
            "stream_url": watch,
            "download_url": watch,
            "permalink": watch,
            "playable": bool(video_id) and (seconds == 0 or seconds >= 45),
            "preview": False,
            "ext": "yt",
        })
        return track


# ====================== YOUTUBE SEARCH PROVIDERS ======================
# Все поисковые источники нормализуют треки к провайдеру "youtube"
# (id = 11-символьный videoId). Воспроизведение/скачивание/шаринг идут
# через YouTubeClient (yt-dlp), зарегистрированный только для playback.

_YOUTUBE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def _duration_seconds(value) -> int:
    if value is None or value == "":
        return 0
    if isinstance(value, (int, float)):
        try:
            return max(0, int(float(value)))
        except (TypeError, ValueError):
            return 0
    text = str(value).strip().replace(",", ".")
    if not text:
        return 0
    try:
        if ":" in text:
            total = 0.0
            for part in text.split(":"):
                total = total * 60 + float(part)
            return max(0, int(total))
        return max(0, int(float(text)))
    except (TypeError, ValueError):
        return 0


def _youtube_normalize_track(
    video_id,
    title="",
    artist="",
    duration=0,
    thumbnail="",
    album=None,
    year=None,
    explicit_artist: bool = False,
) -> dict | None:
    video_id = str(video_id or "").strip()
    if not _YOUTUBE_ID_RE.fullmatch(video_id):
        return None
    seconds = _duration_seconds(duration)
    title = _clean_text(title or "?") or "?"
    artist = _clean_text(artist or "")
    if artist.lower().endswith(" - topic"):
        artist = artist[:-8].strip()
    if not explicit_artist and not artist:
        parts = re.split(r"\s*[-–—]\s+", title, maxsplit=1)
        if len(parts) == 2:
            left, right = parts[0].strip(), parts[1].strip()
            if (
                left and right and len(left) <= 40
                and not left.lower().startswith(("official", "audio", "music", "video"))
            ):
                artist, title = left, right
    if not artist or artist.upper() == "NA":
        artist = "YouTube Music"
    thumb = str(thumbnail or "").strip()
    if thumb.startswith("http://"):
        thumb = "https://" + thumb[7:]
    if thumb:
        artwork = {"150x150": thumb, "480x480": thumb, "1000x1000": thumb}
    else:
        artwork = {
            "150x150": f"https://i.ytimg.com/vi/{video_id}/default.jpg",
            "480x480": f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg",
            "1000x1000": f"https://i.ytimg.com/vi/{video_id}/maxresdefault.jpg",
        }
    watch = f"https://www.youtube.com/watch?v={video_id}"
    track = _base_track("youtube", video_id)
    track.update({
        "title": title,
        "artist": artist,
        "album": _clean_text(album) if album else None,
        "album_id": "",
        "year": year,
        "genre": None,
        "duration_ms": seconds * 1000,
        "artwork": artwork,
        "stream_url": watch,
        "download_url": watch,
        "permalink": watch,
        "playable": (seconds == 0 or seconds >= 45),
        "preview": False,
        "ext": "yt",
    })
    return track


def _pick_thumbnail_url(value, prefer_large: bool = True) -> str:
    best = ""
    best_score = -1
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if isinstance(value.get("url"), str):
            return value["url"]
        value = value.get("thumbnails") or []
    if isinstance(value, list):
        for item in value:
            if isinstance(item, str):
                url = item
                score = 1
            elif isinstance(item, dict):
                url = str(item.get("url") or "")
                score = int(item.get("width") or 0) * int(item.get("height") or 0)
                if not score:
                    score = len(item.get("url") or "")
            else:
                continue
            if url and (score > best_score or not best):
                best, best_score = url, score
    return best


class YouTubeWebClient:
    """Прямой InnerTube WEB-поиск YouTube (без yt-dlp): быстрый и стабильный."""

    name = "youtube_web"
    _API_URL = (
        "https://www.youtube.com/youtubei/v1/search"
        "?key=AIzaSyAO_FJ2SlqU8Q4STEHLGCilw_Y9_11qcW8&prettyPrint=false"
    )
    _CLIENT_VERSION = "2.20240726.00.00"
    _UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36"
    )

    def __init__(self):
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": self._UA,
            "Accept": "application/json",
            "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
        })

    def _parse_tracks(self, data, count: int) -> list[dict]:
        out: list[dict] = []
        seen: set[str] = set()

        def add_renderer(vr: dict) -> None:
            if len(out) >= count:
                return
            vid = vr.get("videoId")
            if (
                not isinstance(vid, str)
                or not _YOUTUBE_ID_RE.fullmatch(vid)
                or vid in seen
            ):
                return
            title = _runs_text(vr.get("title"))
            if not title:
                return
            length = _runs_text(vr.get("lengthText")) or vr.get("lengthSeconds") or 0
            owner = (
                _runs_text(vr.get("ownerText"))
                or _runs_text(vr.get("longBylineText"))
                or _runs_text(vr.get("shortBylineText"))
            )
            thumb = _pick_thumbnail_url(vr.get("thumbnail"))
            track = _youtube_normalize_track(
                vid,
                title=title,
                artist=owner,
                duration=length,
                thumbnail=thumb,
                explicit_artist=False,
            )
            if track is not None:
                seen.add(vid)
                out.append(track)

        def walk(node) -> None:
            if len(out) >= count:
                return
            if isinstance(node, dict):
                for key in ("videoRenderer", "compactVideoRenderer", "gridVideoRenderer"):
                    renderer = node.get(key)
                    if isinstance(renderer, dict):
                        add_renderer(renderer)
                for value in node.values():
                    walk(value)
            elif isinstance(node, list):
                for value in node:
                    walk(value)

        walk(data)
        return out[:count]

    def _search_api(self, query: str, count: int) -> list[dict]:
        body = {
            "context": {
                "client": {
                    "clientName": "WEB",
                    "clientVersion": self._CLIENT_VERSION,
                    "hl": "ru",
                    "gl": "RU",
                    "userAgent": self._UA,
                }
            },
            "query": query,
        }
        headers = {
            "Content-Type": "application/json",
            "X-YouTube-Client-Name": "1",
            "X-YouTube-Client-Version": self._CLIENT_VERSION,
        }
        response = self.session.post(
            self._API_URL, json=body, headers=headers, timeout=4.5,
        )
        response.raise_for_status()
        data = response.json()
        if not isinstance(data, dict):
            return []
        return self._parse_tracks(data, count)

    def _search_html(self, query: str, count: int) -> list[dict]:
        response = self.session.get(
            "https://www.youtube.com/results",
            params={"search_query": query},
            timeout=4.0,
        )
        response.raise_for_status()
        marker = "ytInitialData = "
        idx = response.text.find(marker)
        if idx < 0:
            return []
        data, _ = json.JSONDecoder().raw_decode(response.text[idx + len(marker):])
        return self._parse_tracks(data, count)

    def search(self, query: str, limit: int = 20) -> list[dict]:
        count = max(1, min(int(limit or 20), 50))
        last_error: Exception | None = None
        started = time.monotonic()
        for method in (self._search_api, self._search_html):
            if time.monotonic() - started > 4.0:
                break
            try:
                tracks = method(query, count)
                if tracks:
                    return tracks
            except Exception as exc:
                last_error = exc
                log.info("youtube_web %s failed: %s", method.__name__, exc)
        if last_error is not None:
            raise ProviderError(f"youtube_web: {last_error}") from last_error
        return []

    def suggest(self, query: str, limit: int = 8) -> list[str]:
        try:
            response = self.session.get(
                "https://suggestqueries.google.com/complete/search",
                params={"client": "firefox", "ds": "yt", "hl": "ru", "q": query},
                timeout=2.5,
            )
            response.raise_for_status()
            data = response.json()
            items = data[1] if isinstance(data, list) and len(data) > 1 else []
            if not isinstance(items, list):
                return []
            return [str(item)[:120] for item in items if item][:limit]
        except Exception:
            return []


class YTMusicClient:
    """ytmusicapi: поиск песен через внутренний API YouTube Music."""

    name = "ytmusic"

    def __init__(self):
        self._client = None
        self._lock = threading.RLock()

    def _get_client(self):
        if self._client is None:
            with self._lock:
                if self._client is None:
                    from ytmusicapi import YTMusic
                    self._client = YTMusic()
        return self._client

    def warmup(self) -> None:
        try:
            self._get_client()
        except Exception as exc:
            log.info("ytmusicapi warmup failed: %s", exc)

    @staticmethod
    def _parse_items(raw_items, count: int) -> list[dict]:
        out: list[dict] = []
        for raw in raw_items or []:
            if not isinstance(raw, dict):
                continue
            video_id = raw.get("videoId")
            if not video_id:
                continue
            artists = []
            for artist in raw.get("artists") or []:
                if isinstance(artist, dict):
                    name = _clean_text(artist.get("name") or "")
                    if name:
                        artists.append(name)
                elif isinstance(artist, str):
                    artists.append(_clean_text(artist))
            artist = ", ".join(dict.fromkeys(artists))
            duration = raw.get("duration_seconds")
            if duration in (None, "", 0):
                duration = raw.get("duration") or 0
            thumb = _pick_thumbnail_url(raw.get("thumbnails") or raw.get("thumbnail"))
            album_raw = raw.get("album")
            album = album_raw.get("name") if isinstance(album_raw, dict) else (album_raw if isinstance(album_raw, str) else None)
            year = raw.get("year")
            track = _youtube_normalize_track(
                video_id,
                title=raw.get("title") or "",
                artist=artist,
                duration=duration,
                thumbnail=thumb,
                album=album,
                year=year,
                explicit_artist=bool(artist),
            )
            if track is not None:
                out.append(track)
            if len(out) >= count:
                break
        return out

    def search(self, query: str, limit: int = 20) -> list[dict]:
        count = max(1, min(int(limit or 10), 50))
        try:
            with self._lock:
                client = self._get_client()
                raw = client.search(query, filter="songs", limit=max(20, count))
        except Exception as exc:
            raise ProviderError(f"ytmusicapi: {exc}") from exc
        return self._parse_items(raw, count)

    def suggest(self, query: str, limit: int = 8) -> list[str]:
        try:
            with self._lock:
                client = self._get_client()
                items = client.get_search_suggestions(query)
        except Exception as exc:
            raise ProviderError(f"ytmusicapi suggest: {exc}") from exc
        out: list[str] = []
        for item in items or []:
            text = ""
            if isinstance(item, str):
                text = item
            elif isinstance(item, dict):
                text = str(item.get("text") or item.get("suggestion") or "")
            text = _clean_text(text)
            if text and text not in out:
                out.append(text)
            if len(out) >= limit:
                break
        return out


class _LineDaemonClient:
    """Постоянный дочерний процесс (Java/Node) с JSON-строками stdin/stdout."""

    name = "daemon"

    def __init__(self, command: list[str], cwd: Path, request_timeout: float = 10.0):
        self._command = command
        self._cwd = str(cwd)
        self._request_timeout = float(request_timeout)
        self._proc: subprocess.Popen | None = None
        self._start_lock = threading.Lock()
        self._result_lock = threading.Lock()
        self._ready = threading.Event()
        self._results: "queue.Queue[dict]" = queue.Queue()
        self._atexit_registered = False

    def start(self) -> None:
        with self._start_lock:
            proc = self._proc
            if proc is not None and proc.poll() is None:
                return
            self._ready.clear()
            self._drain_results()
            try:
                proc = subprocess.Popen(
                    self._command,
                    cwd=self._cwd,
                    stdin=subprocess.PIPE,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.DEVNULL,
                    text=True,
                    encoding="utf-8",
                    bufsize=1,
                )
            except Exception as exc:
                log.warning("%s helper start failed: %s", self.name, exc)
                self._proc = None
                return
            self._proc = proc
            threading.Thread(
                target=self._read_loop, args=(proc,), daemon=True,
                name=f"{self.name}-helper",
            ).start()
            if not self._atexit_registered:
                atexit.register(self.stop)
                self._atexit_registered = True

    def stop(self) -> None:
        proc = self._proc
        if proc is not None and proc.poll() is None:
            try:
                proc.terminate()
            except Exception:
                pass
        self._ready.clear()

    def _drain_results(self) -> None:
        while True:
            try:
                self._results.get_nowait()
            except queue.Empty:
                break

    def _read_loop(self, proc: subprocess.Popen) -> None:
        try:
            for line in proc.stdout:
                line = (line or "").strip()
                if not line:
                    continue
                try:
                    msg = json.loads(line)
                except Exception:
                    continue
                if not isinstance(msg, dict):
                    continue
                if msg.get("ready"):
                    self._ready.set()
                    continue
                if "items" in msg or "error" in msg:
                    self._results.put(msg)
        except Exception:
            pass
        finally:
            if self._proc is proc:
                self._ready.clear()
                self._proc = None
            try:
                if proc.stdin:
                    proc.stdin.close()
            except Exception:
                pass
            try:
                proc.wait(timeout=1)
            except Exception:
                pass

    def is_ready(self) -> bool:
        proc = self._proc
        return proc is not None and proc.poll() is None and self._ready.is_set()

    def _request(self, query: str, limit: int) -> list[dict] | None:
        if not self.is_ready():
            self.start()
            if not self._ready.wait(timeout=min(2.5, self._request_timeout)):
                return None
        if not self._result_lock.acquire(blocking=False):
            # Помощник занят другим запросом; не копим очередь.
            return None
        try:
            self._drain_results()
            proc = self._proc
            if proc is None or proc.poll() is not None or not self._ready.is_set():
                return None
            line = (
                base64.b64encode(query.encode("utf-8")).decode("ascii")
                + "\t" + str(max(1, min(int(limit or 20), 50))) + "\n"
            )
            try:
                proc.stdin.write(line)
                proc.stdin.flush()
            except Exception as exc:
                log.info("%s helper write failed: %s", self.name, exc)
                self._ready.clear()
                return None
            try:
                msg = self._results.get(timeout=self._request_timeout)
            except queue.Empty:
                raise ProviderError(f"{self.name}: timeout")
            if not isinstance(msg, dict):
                return None
            if msg.get("error"):
                raise ProviderError(f"{self.name}: {msg.get('error')}")
            items = msg.get("items")
            return items if isinstance(items, list) else []
        finally:
            self._result_lock.release()


class NewPipeClient(_LineDaemonClient):
    """NewPipe Extractor (Java helper) — поиск YouTube Music songs."""

    name = "newpipe"

    def __init__(self):
        base = BASE_DIR / "tools" / "newpipe"
        java = shutil.which("java") or "java"
        self.available = (
            (base / "classes" / "SearchCli.class").is_file()
            and (base / "lib" / "NewPipeExtractor-v0.27.2.jar").is_file()
            and bool(shutil.which("java"))
        )
        classpath = f"{base / 'classes'}:{base / 'lib'}/*"
        super().__init__(
            [java, "-Djava.net.preferIPv4Stack=true", "-cp", classpath, "SearchCli", "--serve"],
            cwd=base,
            request_timeout=25.0,
        )

    def search(self, query: str, limit: int = 20) -> list[dict]:
        if not self.available:
            return []
        items = self._request(query, limit)
        if not items:
            return []
        out: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            track = _youtube_normalize_track(
                item.get("id"),
                title=item.get("title") or "",
                artist=item.get("uploader") or "",
                duration=item.get("duration") or 0,
                thumbnail=item.get("thumbnail") or "",
                explicit_artist=False,
            )
            if track is not None:
                out.append(track)
        return out


class YouTubeJsClient(_LineDaemonClient):
    """YouTube.js (Node helper) — InnerTube /search."""

    name = "youtubejs"

    def __init__(self):
        base = BASE_DIR / "tools" / "youtube_js"
        node = shutil.which("node") or "node"
        self.available = (
            (base / "helper.mjs").is_file()
            and (base / "node_modules" / "youtubei.js" / "package.json").is_file()
            and bool(shutil.which("node"))
        )
        super().__init__(
            [node, str(base / "helper.mjs")],
            cwd=base,
            request_timeout=25.0,
        )

    def search(self, query: str, limit: int = 20) -> list[dict]:
        if not self.available:
            return []
        items = self._request(query, limit)
        if not items:
            return []
        out: list[dict] = []
        for item in items:
            if not isinstance(item, dict):
                continue
            track = _youtube_normalize_track(
                item.get("id"),
                title=item.get("title") or "",
                artist=item.get("uploader") or "",
                duration=item.get("duration") or 0,
                thumbnail=item.get("thumbnail") or "",
                explicit_artist=False,
            )
            if track is not None:
                out.append(track)
        return out


class VeromeClient:
    """Verome API (YouTube Music / Piped) — настраиваемый HTTP-эндпоинт."""

    name = "verome"

    def __init__(self, base_url: str | None = None):
        self.base_url = (
            base_url if base_url is not None
            else os.getenv("VEROME_API_URL", "https://verome-api.deno.dev")
        ).strip().rstrip("/")
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Accept": "application/json",
        })

    def search(self, query: str, limit: int = 20) -> list[dict]:
        if not self.base_url:
            raise ProviderError("verome: VEROME_API_URL не задан")
        count = max(1, min(int(limit or 10), 50))
        try:
            response = self.session.get(
                self.base_url + "/api/search",
                params={"q": query, "filter": "songs"},
                timeout=4,
            )
            if response.status_code >= 400:
                raise ProviderError(f"verome: HTTP {response.status_code}")
            data = response.json()
        except ProviderError:
            raise
        except Exception as exc:
            raise ProviderError(f"verome: {exc}") from exc
        results = data.get("results") if isinstance(data, dict) else data
        if not isinstance(results, list):
            return []
        out: list[dict] = []
        for raw in results:
            if not isinstance(raw, dict):
                continue
            video_id = raw.get("videoId") or raw.get("fallbackVideoId")
            if not video_id:
                continue
            artists = []
            for artist in raw.get("artists") or []:
                if isinstance(artist, dict):
                    name = _clean_text(artist.get("name") or "")
                else:
                    name = _clean_text(artist)
                if name:
                    artists.append(name)
            artist = ", ".join(dict.fromkeys(artists))
            if not artist and raw.get("author"):
                artist = _clean_text(raw.get("author"))
            duration = raw.get("duration_seconds")
            if duration in (None, "", 0):
                duration = raw.get("duration") or raw.get("lengthSeconds") or 0
            thumb = _pick_thumbnail_url(
                raw.get("thumbnails") or raw.get("thumbnail")
                or raw.get("thumbnailUrl") or raw.get("videoThumbnails")
            )
            album_raw = raw.get("album")
            album = album_raw.get("name") if isinstance(album_raw, dict) else (album_raw if isinstance(album_raw, str) else None)
            track = _youtube_normalize_track(
                video_id,
                title=raw.get("title") or "",
                artist=artist,
                duration=duration,
                thumbnail=thumb,
                album=album,
                year=raw.get("year"),
                explicit_artist=bool(artist),
            )
            if track is not None:
                out.append(track)
            if len(out) >= count:
                break
        return out

    def suggest(self, query: str, limit: int = 8) -> list[str]:
        if not self.base_url:
            return []
        response = self.session.get(
            self.base_url + "/api/search/suggestions",
            params={"q": query, "music": "1"},
            timeout=3,
        )
        response.raise_for_status()
        data = response.json() or {}
        items = data.get("suggestions") if isinstance(data, dict) else data
        return [str(x)[:120] for x in (items or []) if x][:limit]


class InvidiousClient:
    """Invidious: публичные инстансы с ротацией и динамическим списком."""

    name = "invidious"
    _FALLBACK_INSTANCES = (
        "https://yt.chocolatemoo53.com",
        "https://invidious.nerdvpn.de",
        "https://inv.nadeko.net",
        "https://yewtu.be",
    )

    def __init__(self, timeout: float = 3.5):
        self.timeout = float(timeout)
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Accept": "application/json",
        })
        self._instances: list[str] = list(self._FALLBACK_INSTANCES)
        self._instances_ts = 0.0
        self._instances_lock = threading.Lock()
        self._dead_until: dict[str, float] = {}
        self._audio_cache: dict[str, dict] = {}
        self._audio_cache_lock = threading.Lock()

    _AUDIO_ITAGS = (140, 251)
    _AUDIO_CACHE_TTL = float(os.getenv("INVIDIOUS_AUDIO_URL_TTL", "900"))
    _AUDIO_UA = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
        "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
    )

    def _audio_instances(self) -> list[str]:
        """Порядок инстансов для аудио: проверенный основной всегда первым."""
        with self._instances_lock:
            candidates = list(self._instances)
        now = time.monotonic()
        primary = self._FALLBACK_INSTANCES[0]
        ordered: list[str] = []
        if primary in candidates:
            ordered.append(primary)
        ordered.extend(
            base for base in candidates
            if base not in ordered and self._dead_until.get(base, 0.0) <= now
        )
        ordered.extend(
            base for base in self._FALLBACK_INSTANCES
            if base not in ordered
        )
        return ordered

    @staticmethod
    def _audio_headers(range_header: str | None = None) -> dict:
        headers = {
            "User-Agent": InvidiousClient._AUDIO_UA,
            "Accept": "*/*",
        }
        if range_header:
            headers["Range"] = range_header
        return headers

    @staticmethod
    def _audio_response_ok(response) -> bool:
        if response.status_code not in (200, 206):
            return False
        ctype = (response.headers.get("Content-Type") or "").lower()
        return "audio" in ctype or "octet-stream" in ctype or "video/mp4" in ctype

    def invalidate_audio(self, video_id: str) -> None:
        with self._audio_cache_lock:
            self._audio_cache.pop(str(video_id or ""), None)

    def resolve_audio(self, video_id: str, skip: set[tuple[str, int]] | None = None) -> dict:
        """Возвращает (и кэширует) прямую аудио-ссылку через /latest_version."""
        video_id = str(video_id or "").strip()
        if not _YOUTUBE_ID_RE.fullmatch(video_id):
            raise ProviderError("invidious: некорректный video id")
        skip = skip or set()
        now = time.monotonic()
        with self._audio_cache_lock:
            entry = self._audio_cache.get(video_id)
        if (
            entry
            and now - float(entry.get("ts") or 0.0) < self._AUDIO_CACHE_TTL
            and (entry.get("base"), entry.get("itag")) not in skip
        ):
            return dict(entry)
        last_error = ""
        for base in self._audio_instances()[:4]:
            for itag in self._AUDIO_ITAGS:
                if (base, itag) in skip:
                    continue
                started = time.monotonic()
                try:
                    resolve = self.session.get(
                        base + "/latest_version",
                        params={"id": video_id, "itag": str(itag), "local": "true"},
                        headers={
                            "User-Agent": self._AUDIO_UA,
                            "Accept": "*/*",
                        },
                        timeout=(4, 8),
                        allow_redirects=False,
                        stream=True,
                    )
                    status = resolve.status_code
                    location = resolve.headers.get("Location") or ""
                    resolve.close()
                    if status not in (301, 302, 303, 307, 308) or not location:
                        last_error = f"{base}: HTTP {status}"
                        continue
                    target = urljoin(base + "/", location)
                    ctype = "audio/webm" if itag in (249, 250, 251) else "audio/mp4"
                    entry = {
                        "url": target,
                        "ctype": ctype,
                        "itag": itag,
                        "base": base,
                        "ts": time.monotonic(),
                    }
                    with self._audio_cache_lock:
                        self._audio_cache[video_id] = entry
                    log.info(
                        "invidious: audio resolved id=%s itag=%s in %.2fs (%s)",
                        video_id, itag, time.monotonic() - started, base,
                    )
                    return dict(entry)
                except Exception as exc:
                    last_error = f"{base} itag={itag}: {exc}"
                    log.info(
                        "invidious: audio resolve failed id=%s itag=%s: %s",
                        video_id, itag, exc,
                    )
        raise ProviderError(
            f"invidious: не удалось получить аудио {video_id}: {last_error[:180]}"
        )

    def open_audio(self, video_id: str, range_header: str | None = None):
        """Открывает аудио-поток Invidious с Range; кэширует прямую ссылку."""
        video_id = str(video_id or "").strip()
        headers = self._audio_headers(range_header)
        now = time.monotonic()
        with self._audio_cache_lock:
            entry = self._audio_cache.get(video_id)
        if entry and now - float(entry.get("ts") or 0.0) < self._AUDIO_CACHE_TTL:
            try:
                response = self.session.get(
                    entry["url"], headers=headers, stream=True,
                    timeout=(5, 20), allow_redirects=True,
                )
                if self._audio_response_ok(response):
                    return response
                status = response.status_code
                response.close()
                log.info(
                    "invidious: cached audio url rejected id=%s http=%s",
                    video_id, status,
                )
            except Exception as exc:
                log.info(
                    "invidious: cached audio url failed id=%s: %s",
                    video_id, exc,
                )
            self.invalidate_audio(video_id)

        last_error = ""
        failed: set[tuple[str, int]] = set()
        for attempt in range(6):
            try:
                resolved = self.resolve_audio(video_id, skip=failed)
            except ProviderError as exc:
                last_error = str(exc)
                break
            target = resolved.get("url")
            identity = (str(resolved.get("base") or ""), int(resolved.get("itag") or 0))
            if not target:
                failed.add(identity)
                continue
            try:
                response = self.session.get(
                    target, headers=headers, stream=True,
                    timeout=(5, 20), allow_redirects=True,
                )
                if self._audio_response_ok(response):
                    # Обновляем кэш финальным URL (после редиректа).
                    final_url = response.url or target
                    if final_url != target:
                        with self._audio_cache_lock:
                            cached = self._audio_cache.get(video_id)
                            if cached:
                                cached["url"] = final_url
                    return response
                status = response.status_code
                ctype = response.headers.get("Content-Type")
                response.close()
                last_error = f"HTTP {status} {ctype or ''}".strip()
            except Exception as exc:
                last_error = str(exc)
            log.info(
                "invidious: audio open failed id=%s attempt=%s itag=%s: %s",
                video_id, attempt + 1, resolved.get("itag"), last_error,
            )
            failed.add(identity)
            self.invalidate_audio(video_id)
        raise ProviderError(
            f"invidious: не удалось открыть аудио {video_id}: {last_error[:180]}"
        )

    def download_audio(
        self, video_id: str, dst: Path, force: bool = False,
        timeout: float | None = None,
    ) -> None:
        """Скачивает аудио (m4a/webm) во временный файл dst для конвертации в MP3."""
        if force:
            self.invalidate_audio(video_id)
        limit = float(timeout if timeout is not None else max(
            HTTP_DOWNLOAD_TIMEOUT,
            float(os.getenv("YM_YT_AUDIO_DOWNLOAD_TIMEOUT", "240")),
        ))
        deadline = time.monotonic() + limit
        response = self.open_audio(video_id, None)
        try:
            first = b""
            with dst.open("wb") as fh:
                for chunk in response.iter_content(chunk_size=256 * 1024):
                    if time.monotonic() > deadline:
                        raise TimeoutError(
                            f"invidious: download timed out after {limit:.0f}s"
                        )
                    if not chunk:
                        continue
                    if not first:
                        first = chunk
                    fh.write(chunk)
            if len(first) < 16 or dst.stat().st_size <= 1024:
                raise ProviderError("invidious: пустой аудиофайл")
        finally:
            response.close()

    def _refresh_instances(self) -> None:
        now = time.monotonic()
        with self._instances_lock:
            if self._instances_ts and now - self._instances_ts < 1800:
                return
            self._instances_ts = now
            try:
                response = self.session.get(
                    "https://api.invidious.io/instances.json",
                    params={"sort_by": "type,users"},
                    timeout=4,
                )
                response.raise_for_status()
                discovered: list[str] = []
                for entry in response.json() or []:
                    if not isinstance(entry, list) or len(entry) < 2:
                        continue
                    info = entry[1] if isinstance(entry[1], dict) else {}
                    uri = str(info.get("uri") or "").rstrip("/")
                    if (
                        uri.startswith("https://")
                        and info.get("type", "https") == "https"
                        and info.get("api") is not False
                    ):
                        discovered.append(uri)
                merged = list(dict.fromkeys([*self._instances, *discovered]))
                self._instances = merged
            except Exception as exc:
                log.info("invidious instances refresh failed: %s", exc)

    def _mark_dead(self, base: str, ttl: float = 300.0) -> None:
        self._dead_until[base] = time.monotonic() + ttl
        with self._instances_lock:
            if base in self._instances and len(self._instances) > 1:
                self._instances = [x for x in self._instances if x != base] + [base]

    def _promote(self, base: str) -> None:
        with self._instances_lock:
            if base in self._instances:
                self._instances = [base] + [x for x in self._instances if x != base]

    def search(self, query: str, limit: int = 20) -> list[dict]:
        count = max(1, min(int(limit or 10), 50))
        self._refresh_instances()
        now = time.monotonic()
        with self._instances_lock:
            candidates = list(self._instances)
        alive = [base for base in candidates if self._dead_until.get(base, 0.0) <= now]
        if not alive:
            alive = candidates[:3]
            for base in alive:
                self._dead_until.pop(base, None)
        last_error = ""
        for base in alive[:8]:
            try:
                response = self.session.get(
                    base + "/api/v1/search",
                    params={"q": query, "type": "video"},
                    timeout=self.timeout,
                )
                if response.status_code != 200:
                    last_error = f"HTTP {response.status_code}"
                    self._mark_dead(base)
                    continue
                text = response.text or ""
                if not text.lstrip().startswith("["):
                    last_error = "non-json response"
                    self._mark_dead(base)
                    continue
                data = response.json()
                if not isinstance(data, list):
                    self._mark_dead(base)
                    continue
                out: list[dict] = []
                for raw in data:
                    if not isinstance(raw, dict):
                        continue
                    if raw.get("type") not in (None, "video"):
                        continue
                    video_id = raw.get("videoId")
                    if not video_id:
                        continue
                    thumb = f"https://i.ytimg.com/vi/{video_id}/hqdefault.jpg"
                    track = _youtube_normalize_track(
                        video_id,
                        title=raw.get("title") or "",
                        artist=raw.get("author") or raw.get("uploader") or "",
                        duration=raw.get("lengthSeconds") or raw.get("duration") or 0,
                        thumbnail=thumb,
                        explicit_artist=False,
                    )
                    if track is not None:
                        out.append(track)
                    if len(out) >= count:
                        break
                if out:
                    self._promote(base)
                    self._dead_until.pop(base, None)
                    return out
            except Exception as exc:
                last_error = str(exc)
                self._mark_dead(base)
                continue
        if last_error:
            raise ProviderError(f"invidious: {last_error}")
        return []

    def suggest(self, query: str, limit: int = 8) -> list[str]:
        now = time.monotonic()
        with self._instances_lock:
            candidates = list(self._instances)
        for base in candidates[:4]:
            if self._dead_until.get(base, 0.0) > now:
                continue
            try:
                response = self.session.get(
                    base + "/api/v1/search/suggestions",
                    params={"q": query},
                    timeout=2.5,
                )
                if response.status_code != 200:
                    continue
                data = response.json() or {}
                items = data.get("suggestions") if isinstance(data, dict) else data
                if isinstance(items, list) and items:
                    return [str(x)[:120] for x in items if x][:limit]
            except Exception:
                continue
        return []


_INVIDIOUS_AUDIO_FALLBACK: object | None = None


def _get_invidious_client() -> object:
    """Общий Invidious-клиент для playback/download (даже вне _init_providers)."""
    global _INVIDIOUS_AUDIO_FALLBACK
    client = PROVIDERS.get("invidious")
    if client is not None and callable(getattr(client, "open_audio", None)):
        return client
    if _INVIDIOUS_AUDIO_FALLBACK is None:
        _INVIDIOUS_AUDIO_FALLBACK = InvidiousClient()
    return _INVIDIOUS_AUDIO_FALLBACK


class WikimediaCommonsClient:
    """Wikimedia Commons: свободные аудио/музыка, прямые OGG/MP3/FLAC без ключей."""

    name = "commons"

    def __init__(self, base_url: str = COMMONS_API_URL):
        self.base_url = base_url
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Referer": "https://commons.wikimedia.org/",
        })

    def search(self, query: str, limit: int = 10) -> list[dict]:
        params = {
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrsearch": f"filetype:audio {query}",
            "gsrnamespace": 6,
            "gsrlimit": max(1, min(limit, 20)),
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": 300,
        }
        resp = self.session.get(self.base_url, params=params, timeout=20)
        resp.raise_for_status()
        payload = resp.json()
        pages = ((payload.get("query") or {}).get("pages") or {}).values()
        out = []
        for page in pages:
            track = self._normalize(page)
            if track and track["playable"]:
                out.append(track)
        return out

    def get_track(self, track_id: str) -> dict | None:
        if not track_id:
            return None
        params = {
            "action": "query",
            "format": "json",
            "pageids": track_id,
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": 300,
        }
        resp = self.session.get(self.base_url, params=params, timeout=20)
        resp.raise_for_status()
        pages = ((resp.json().get("query") or {}).get("pages") or {}).values()
        for page in pages:
            track = self._normalize(page)
            if track and track["playable"]:
                return track
        return None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        out = []
        for tid in track_ids:
            try:
                track = self.get_track(tid)
            except Exception as e:
                log.info("Commons get_track(%s) failed: %s", tid, e)
                continue
            if track:
                out.append(track)
        return out

    def resolve_stream(self, track: dict) -> str | None:
        return track.get("download_url") or track.get("stream_url")

    def _normalize(self, page: dict) -> dict | None:
        info = (page.get("imageinfo") or [{}])[0]
        mime = str(info.get("mime") or "").lower()
        if mime not in {
            "audio/ogg", "application/ogg", "audio/mpeg", "audio/wav",
            "audio/x-wav", "audio/flac", "audio/x-flac",
        }:
            return None
        url = info.get("url")
        if not url:
            return None
        url = str(url).split("?", 1)[0]
        duration_ms = _parse_duration_ms(info.get("duration"))
        title = re.sub(r"^File:", "", str(page.get("title") or "?"))
        title = re.sub(r"\.(ogg|oga|mp3|wav|flac)$", "", title, flags=re.I)
        meta = info.get("extmetadata") or {}

        def meta_text(key: str) -> str:
            value = (meta.get(key) or {}).get("value")
            value = re.sub(r"<[^>]+>", "", str(value or ""))
            return _clean_text(value)

        artist = meta_text("Artist") or meta_text("Credit") or "Wikimedia Commons"
        if len(artist) > 90:
            artist = artist[:87] + "..."
        thumb = info.get("thumburl") or ""
        artwork = {}
        if thumb and "fileicon" not in thumb:
            artwork = {"150x150": thumb, "480x480": thumb, "1000x1000": thumb}
        ext = mime.split("/")[-1].replace("x-", "")
        track = _base_track("commons", page.get("pageid") or url)
        track.update({
            "title": title,
            "artist": artist,
            "album": None,
            "duration_ms": duration_ms,
            "artwork": artwork,
            "stream_url": url,
            "download_url": url,
            "permalink": info.get("descriptionurl"),
            "playable": duration_ms == 0 or duration_ms >= 45000,
            "preview": False,
            "ext": ext,
        })
        return track


class DydkiClient:
    """Dydki.net: популярный MP3-каталог; прямой HTML или Jina Reader при геоблоке."""

    name = "dydki"
    # HTML-поиск Dydki слишком медленный для общего поиска; используем только
    # как проверенный fallback при скачивании.
    search_enabled = False
    _BAD = (
        "минус", "караоке", "cover", "remix", "instrumental", "slowed",
        "speed up", "8d", "bass boost", "phonk", "ремикс", "кавер",
        "концерт", "тикток", "tiktok", "parody", "мем", "микс", "сборник",
        "remake", "reupload", "orig.", "заказ", "acapella", "a cappella",
        "backing track", "tribute",
    )

    def __init__(self, base_url: str = DYDKI_BASE_URL, reader_url: str = DYDKI_READER_URL):
        self.base_url = base_url
        self.reader_url = reader_url
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
            "Accept": "text/html,application/xhtml+xml",
            "Referer": "https://dydki.net/",
        })

    def _fetch(self, query: str, budget: float | None = None) -> str:
        deadline = (time.monotonic() + budget) if budget is not None else None
        direct = self.base_url + "/?mp3=" + quote(query)
        direct_timeout = DYDKI_DIRECT_TIMEOUT
        if budget is not None:
            direct_timeout = min(direct_timeout, max(0.5, budget))
        try:
            resp = self.session.get(
                direct, timeout=(min(2.0, direct_timeout), direct_timeout),
                allow_redirects=True,
            )
            if resp.status_code == 200 and 'class="chkd"' in resp.text:
                return resp.text
        except Exception as e:
            log.info("Dydki direct failed: %s", e)
        reader_left = DYDKI_READER_TIMEOUT
        if deadline is not None:
            reader_left = deadline - time.monotonic()
            if reader_left <= 0.4:
                raise TimeoutError("Dydki: бюджет поиска исчерпан")
        reader_left = min(DYDKI_READER_TIMEOUT, max(0.4, reader_left))
        reader = self.reader_url + "?mp3=" + quote(query)
        resp = self.session.get(
            reader,
            timeout=(min(2.0, reader_left), reader_left),
            headers={"X-Return-Format": "html", "Accept": "text/html"},
        )
        resp.raise_for_status()
        if 'class="chkd"' not in resp.text:
            raise ProviderError("Dydki: не удалось получить HTML с результатами")
        return resp.text

    def search(self, query: str, limit: int = 10, budget: float | None = None) -> list[dict]:
        html_text = self._fetch(query, budget=budget)
        tracks = self._parse(html_text, query)
        return tracks[:max(1, min(limit, 20))]

    def get_track(self, track_id: str) -> dict | None:
        return None

    def get_track_for_row(self, track_id: str, row: dict) -> dict | None:
        title = (row.get("title") or "").strip()
        artist = (row.get("artist") or "").strip()
        want_title = _norm_text(title)
        want_artist = _norm_text(artist)
        want_dur = int(row.get("duration_ms") or 0)
        queries = []
        if artist and title:
            queries.append(f"{artist} {title}")
        if title and (not artist or _norm_text(title) != _norm_text(f"{artist} {title}")):
            queries.append(title)
        best: dict | None = None
        best_score = 0
        deadline = time.monotonic() + DYDKI_LOOKUP_BUDGET
        started = time.monotonic()
        for query in queries:
            left = deadline - time.monotonic()
            if left <= 0.5:
                break
            try:
                tracks = self.search(query, 20, budget=left)
            except Exception as exc:
                log.info("Dydki lookup failed in %.2fs: %s", time.monotonic() - started, exc)
                continue
            for track in tracks:
                if str(track.get("id")) == str(track_id):
                    return track
                got_title = _norm_text(track.get("title") or "")
                got_artist = _norm_text(track.get("artist") or "")
                got_dur = int(track.get("duration_ms") or 0)
                if want_dur and got_dur and abs(got_dur - want_dur) > 15000:
                    continue
                score = 0
                if want_title and got_title == want_title:
                    score += 6
                elif want_title and (want_title in got_title or got_title in want_title):
                    score += 3
                if want_artist and got_artist:
                    if want_artist in got_artist or got_artist in want_artist:
                        score += 2
                    elif not (set(want_artist.split()) & set(got_artist.split())):
                        score -= 4
                if want_dur and got_dur:
                    diff = abs(got_dur - want_dur)
                    if diff <= 3000:
                        score += 3
                    elif diff <= FAST_ALT_DURATION_TOLERANCE_MS:
                        score += 1
                if score > best_score:
                    best_score = score
                    best = track
        if best is not None:
            log.info("Dydki lookup %.2fs score=%s", time.monotonic() - started, best_score)
        return best if best_score >= 3 else None

    def get_tracks(self, track_ids: list[str]) -> list[dict]:
        return []

    def resolve_stream(self, track: dict) -> str | None:
        return track.get("download_url") or track.get("stream_url")

    def _parse(self, html_text: str, query: str) -> list[dict]:
        blocks = re.split(r'(?=<div class="chkd" data-mp3=")', html_text)
        q = _norm_text(query)
        out: list[dict] = []
        seen: set[str] = set()
        for block in blocks[1:]:
            url_match = re.search(r'data-mp3="([^"]+)"', block)
            artist_match = re.search(r'class="track__artist"[^>]*>(.*?)</a>', block, re.S)
            title_match = re.search(r'class="track__title"[^>]*>(.*?)</a>', block, re.S)
            if not (url_match and artist_match and title_match):
                continue
            artist = _clean_text(re.sub(r"<[^>]+>", "", artist_match.group(1)))
            title = _clean_text(re.sub(r"<[^>]+>", "", title_match.group(1)))
            audio_url = html.unescape(url_match.group(1))
            if not artist or not title or not audio_url.startswith("http"):
                continue
            text = _norm_text(f"{artist} {title}")
            if any(word in text for word in self._BAD if word not in q):
                continue
            if "#" in text or text.startswith("dj ") or " dj " in text:
                if "dj" not in q:
                    continue
            qtokens = [token for token in q.split() if len(token) > 2]
            if qtokens:
                covered = sum(1 for token in qtokens if token in text)
                if covered < min(2, len(qtokens)):
                    continue
            identity = f"{_norm_text(title)}|{_norm_text(artist)}"
            if identity in seen:
                continue
            seen.add(identity)
            dur_match = re.search(r'class="dur">([^<]+)</span>', block)
            duration_ms = _parse_duration_ms(dur_match.group(1)) if dur_match else 0
            if duration_ms and duration_ms < 45000:
                continue
            link_match = re.search(r'class="link[^"]*" href="([^"]+)"', block)
            permalink = self.base_url + link_match.group(1).lstrip("/") if link_match else None
            native_id = hashlib.sha1(audio_url.encode()).hexdigest()[:20]
            track = _base_track("dydki", native_id)
            track.update({
                "title": title,
                "artist": artist,
                "album": None,
                "duration_ms": duration_ms,
                "artwork": {},
                "stream_url": audio_url,
                "download_url": audio_url,
                "permalink": permalink,
                "playable": duration_ms == 0 or duration_ms >= 45000,
                "preview": False,
                "ext": "mp3",
            })
            out.append(track)
        return out


class HumyClient:
    """Провайдер Humy (https://app.humy.xyz/music/api/). Основной источник поиска.
    Работает синхронно через requests; вызовы оборачиваются в asyncio.to_thread.
    Яндекс и остальные провайдеры используются только как фолбэк при ошибке Humy.
    """

    name = "humy"

    def __init__(self, token: str = "", base_url: str = "https://app.humy.xyz",
                 timeout: float = 25.0):
        self.token = token
        self.base = base_url.rstrip("/") + "/music/api/"
        self.timeout = timeout
        self.session = requests.Session()
        self.session.headers.update({
            "User-Agent": "Mozilla/5.0 (iPhone; CPU iPhone OS 18_7 like Mac OS X) AppleWebKit/605.1.15",
            "Referer": "https://app.humy.xyz/music/",
            "Accept": "application/json",
        })
        if token:
            self.session.headers["Authorization"] = "Bearer " + token

    def _request(self, method: str, path: str, **kw) -> dict:
        timeout = kw.pop("timeout", self.timeout)
        r = self.session.request(method, self.base + path, timeout=timeout, **kw)
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400:
            raise ProviderError(data.get("error") or f"HTTP {r.status_code}")
        return data

    @staticmethod
    def _norm_duration(value) -> int:
        try:
            d = int(value or 0)
        except (TypeError, ValueError):
            return 0
        # Humy может отдавать длительность в секундах — приводим к мс.
        return d if d >= 1000 else d * 1000

    def search(self, query: str, limit: int = 10) -> list[dict]:
        data = self._request("GET", "search", params={"q": query})
        out: list[dict] = []
        for t in (data.get("tracks") or [])[: max(1, min(limit, 50))]:
            key = t.get("key")
            if not key:
                continue
            duration_ms = self._norm_duration(t.get("duration"))
            art = t.get("art") or ""
            out.append({
                "provider": "humy",
                "id": key,
                "key": f"humy:{key}",
                "title": t.get("title") or "?",
                "artist": t.get("artist") or "—",
                "album": t.get("album") or None,
                "duration_ms": duration_ms,
                "cover": art,
                "artwork": {"480x480": art} if art else {},
                "stream_url": None,
                "download_url": None,
                "permalink": f"https://app.humy.xyz/music/track/{key}",
                "playable": duration_ms >= 45000,
                "preview": False,
                "ext": "mp3",
            })
        return out

    def resolve_stream(self, track: dict) -> str | None:
        key = str(track.get("id") or track.get("key") or "")
        if key.startswith("humy:"):
            key = key.split(":", 1)[1]
        if not key:
            return None
        body = {"key": key, "wait": True}
        for _ in range(20):  # до ~10 с ожидания готового потока
            try:
                data = self._request("POST", "prepare", json=body)
            except Exception:
                time.sleep(0.5)
                continue
            state = data.get("state")
            if state in ("ready", "streaming") and data.get("url"):
                return urljoin("https://app.humy.xyz", data["url"])
            if state == "failed":
                raise ProviderError(data.get("error") or "prepare failed")
            time.sleep(0.5)
        raise ProviderError("Humy prepare timeout")

    def get_track_for_row(self, track_id: str, row: dict) -> dict | None:
        track = dict(row or {})
        track["provider"] = "humy"
        track["id"] = track_id
        track["key"] = f"humy:{track_id}"
        try:
            url = self.resolve_stream(track)
        except Exception:
            url = None
        track["stream_url"] = url
        track["download_url"] = url
        return track

    def get_track(self, track_id: str) -> dict | None:
        try:
            url = self.resolve_stream({"id": track_id})
        except Exception:
            url = None
        return {
            "provider": "humy",
            "id": track_id,
            "key": f"humy:{track_id}",
            "title": "?",
            "artist": "?",
            "duration_ms": 0,
            "stream_url": url,
            "download_url": url,
            "playable": False,
            "ext": "mp3",
        }


def _init_providers() -> dict:
    """Инициализация источников: только YouTube-поисковики + playback yt-dlp."""
    providers: dict[str, object] = {}
    specs = (
        ("youtube_web", YouTubeWebClient),
        ("ytmusic", YTMusicClient),
        ("newpipe", NewPipeClient),
        ("youtubejs", YouTubeJsClient),
        ("verome", VeromeClient),
        ("invidious", InvidiousClient),
    )
    for key, cls in specs:
        try:
            client = cls()
            if getattr(client, "available", True) is False:
                log.warning("%s: зависимости не найдены — источник отключён", key)
                continue
            providers[key] = client
            log.info("YouTube поиск: %s готов", key)
        except Exception:
            log.exception("YouTube поиск: %s не инициализирован", key)
    try:
        youtube = YouTubeClient()
        youtube.search_enabled = False
        providers["youtube"] = youtube
        log.info("YouTube (yt-dlp) готов к воспроизведению и скачиванию")
    except Exception:
        log.exception("YouTube playback клиент недоступен")
    if not providers:
        raise RuntimeError("ни один источник не доступен")
    return providers

_PROVIDER_WEIGHT = {
    "dydki": 32,
    "youtube": 30,
    "yandex": 28,
    "kuwo": 24,
    "jiosaavn": 22,
    "soundcloud": 4,
    "audius": 33,
    "jamendo": 3,
    "ftu": 2,
    "openverse": 2,
    "ccmixter": 2,
    "archive": -120,
    "commons": 5,
    "vk": 42,
}

_JUNK_WORDS = (
    "karaoke", "instrumental", "in the style of", "originally performed",
    "made famous", "tribute", "backing track", "ringtone", "片段", "铃声", "试听",
    "reaction", "reacts", "react", "reaccion", "reacción", "podcast", "interview",
    "documentary", "explained", "making of", "behind the scenes", "tutorial",
    "guitar cover", "piano cover", "drum cover", "8d audio", "bass boosted",
    "slowed", "reverb", "medley", "mashup", "remix", "cover", "bootleg",
    "flip", "edit", "learn english", "nauka", "just dance", "sundance",
    "abrissbirne", "videoo", "midifind", "trump", "parody", "sings",
    "ai cover", "ai version", "techno", "dnb", "nightcore", "dab",
    "meme", "funny", "prank", "shorts", "混音", "multitrack",
    "учим английский", "английский", "翻奏", "翻唱", "伴奏", "翻自",
    "rehearsal", "grammys", "songs on the couch", "pronunciation",
    "spoken word", "audiobook", "episodio", "choreography", "reupload",
    "remake", "перевод", "субтитр", "what makes", "mix great",
    "talang", "tv4", "the voice", "x factor", "xfactor", "got talent",
    "audition", "talent show", "live at", "live performance", "concert",
    "tour", "idol", "battle rounds", "blind audition",
)

_LIVE_ALBUM_MARKERS = (
    "live", "concert", "tour", "festival", "broadcast", "manila", "yokohama",
    "bucharest", "copenhagen", "tokyo", "wembley", "santiago", "moscow",
    "new york", "los angeles", "paris", "london", "rio", "1992", "1996",
    "1997", "1987", "концерт", "выступление",
)
_COMPILATION_ALBUM_MARKERS = (
    "greatest hits", "best of", "anthology", "collection", "essential",
    "definitive", "hits", "compilation", "сборник", "сборники", "лучшее",
    "избранное", "various artists", "разные исполнители", "various",
)

_GENERIC_ARTISTS = {
    "youtube music", "youtube", "openverse", "internet archive", "ccmixter",
    "—", "", "na", "n a",
}


def _norm_text(value) -> str:
    text = html.unescape(str(value or "")).lower()
    text = re.sub(r"[^\w\s]+", " ", text, flags=re.UNICODE)
    return re.sub(r"\s+", " ", text).strip()


def _track_identity(track: dict) -> str:
    title = re.sub(r"[^\w]+", "", _norm_text(track.get("title")), flags=re.UNICODE)
    artist = _norm_text(track.get("artist"))
    if artist in _GENERIC_ARTISTS:
        return title or track_key(track)
    artist_key = re.sub(r"[^\w]+", "", artist, flags=re.UNICODE)
    return f"{title}|{artist_key}" if title else track_key(track)


def _is_junk_track(track: dict, query: str) -> bool:
    q = _norm_text(query)
    if any(
        _marker_present(q, (word,)) or word in q
        for word in ("karaoke", "instrumental", "cover", "remix", "ringtone")
    ):
        return False
    text = _norm_text(
        f"{track.get('title') or ''} {track.get('artist') or ''}"
        f" {track.get('album') or ''} {track.get('version') or ''}"
    )
    for word in _JUNK_WORDS:
        if word in q:
            continue
        # Для латиницы/кириллицы — только целые слова: иначе «dab»
        # выкидывает все треки Dabro, а «edit» — Meditation.
        if re.search(r"[\u4e00-\u9fff\u3040-\u30ff\uac00-\ud7af]", word):
            if word in text:
                return True
        elif _marker_present(text, (word,)):
            return True
    return False


def _marker_present(text: str, markers: tuple[str, ...]) -> bool:
    """Match whole words/phrases so 'live' doesn't fire inside 'Oliver'."""
    normalized = " " + _norm_text(text) + " "
    if normalized.strip() == "":
        return False
    for marker in markers:
        needle = _norm_text(marker)
        if not needle:
            continue
        if re.search(r"(?<!\w)" + re.escape(needle) + r"(?!\w)", normalized):
            return True
    return False


def _is_various_artist(artist: str) -> bool:
    compact = _norm_text(artist)
    if not compact:
        return False
    if compact in {"various", "v a", "va", "разные исполнители"}:
        return True
    return bool(re.search(r"(?<!\w)(various artists?|разные исполнители)(?!\w)", compact))


def _artist_matches_track(track_artist, artist_names: list[str]) -> bool:
    """True when track artist is the resolved artist (including collab segments)."""
    raw = str(track_artist or "").strip()
    if not raw:
        return False
    names = [str(n).strip() for n in artist_names if str(n or "").strip()]
    if not names:
        return True
    segments = [raw]
    segments.extend(
        seg.strip() for seg in re.split(
            r"\s*(?:,|&|/|;|\bfeat\.?\b|\bft\.?\b|\bwith\b|\bx\b)\s*",
            raw, flags=re.I,
        ) if seg.strip()
    )
    for name in names:
        for segment in segments:
            score, kind = _artist_match_score(name, segment)
            if kind and score >= 0.90:
                return True
            q = _artist_compact(name)
            c = _artist_compact(segment)
            if q and c and (c.startswith(q + " ") or q.startswith(c + " ")):
                return True
    return False


def _score_track(track: dict, query: str) -> int:
    q = _norm_text(query)
    title = _norm_text(track.get("title"))
    artist = _norm_text(track.get("artist"))
    album = _norm_text(track.get("album"))
    version = _norm_text(track.get("version"))
    if not q:
        return 0

    score = _PROVIDER_WEIGHT.get(str(track.get("provider") or ""), 0)
    score += max(0, 24 - int(track.get("_rank") or 0) * 3)
    if track.get("_artist_catalog"):
        score += 170
        catalog_rank = max(0, int(track.get("_artist_catalog_rank") or 0))
        score += max(0, 18 - catalog_rank // 25)
    tokens = [token for token in q.split() if token]
    title_tokens = set(title.split())
    artist_tokens = set(artist.split())

    if q in title:
        score += 70
    if q in artist:
        score += 45
    if title == q:
        score += 60
    if title and all(token in tokens for token in title_tokens):
        score += 20
    if artist_tokens and all(token in tokens for token in artist_tokens):
        score += 150

    for token in tokens:
        if token in title_tokens:
            score += 14
        elif token in title:
            score += 7
        if token in artist_tokens:
            score += 12
        elif token in artist:
            score += 5
        if token in album:
            score += 2

    covered = sum(1 for token in tokens if token in title or token in artist)
    score += int(25 * covered / max(1, len(tokens)))

    # Перезаливы с точным названием в заголовке, но чужим исполнителем
    # (SoundCloud/Audius-аплоады) не должны обгонять официальные каталоги.
    provider = str(track.get("provider") or "")
    if provider in {"soundcloud", "audius", "archive"} and q in title:
        if artist not in _GENERIC_ARTISTS and not any(token in artist for token in tokens):
            score -= 140
    if provider == "archive" and artist in _GENERIC_ARTISTS:
        score -= 100
    if provider == "kuwo":
        if len(tokens) > 1 and not any(token in artist for token in tokens):
            score -= 45
        if not re.search(r"[\u4e00-\u9fff]", q) and re.search(r"[\u4e00-\u9fff]", title):
            score -= 50
    if "#" in title:
        score -= 30
    # Официальные студийные релизы важнее концертников и сборников.
    # "Various Artists" и компиляции часто подмешивают чужие версии треков.
    if _is_various_artist(artist) or _is_various_artist(album):
        score -= 260
    if album:
        if _marker_present(album, _LIVE_ALBUM_MARKERS):
            score -= 140
        if _marker_present(album, _COMPILATION_ALBUM_MARKERS):
            score -= 380
        if title and (album == title or album.startswith(title + " ") or title in album):
            score += 38
    else:
        score -= 12
    if version:
        score -= 60
    if track.get("genre"):
        score += 4
    text = f"{title} {artist} {album} {version}"
    if re.search(r"\b(19|20)\d{2}\b", text):
        score -= 60
    if (
        len(tokens) > 1
        and artist
        and artist not in _GENERIC_ARTISTS
        and not any(token in artist for token in tokens)
    ):
        score -= 55
    penalties = {
        "karaoke": -140,
        "instrumental": -70,
        "in the style of": -100,
        "originally performed": -100,
        "made famous": -100,
        "tribute": -70,
        "backing track": -100,
        "ringtone": -120,
        "片段": -140,
        "铃声": -140,
        "试听": -140,
        "remix": -30,
        "cover": -35,
        "live": -18,
        "lyrics": -12,
        "lyric video": -35,
        "sped up": -60,
        "slowed": -30,
        "nightcore": -80,
        "8d audio": -60,
        "bass boosted": -50,
        "bass boost": -50,
        "bootleg": -45,
        "mashup": -35,
        "flip": -25,
        "edit": -18,
        "mix": -12,
        "trap": -15,
        "piano version": -30,
        "фортепиан": -30,
        "混音": -60,
        "flac": -25,
        "sleep": -60,
        "subtitles": -20,
        "sub español": -20,
        "가사": -20,
        "study": -40,
        "studying": -40,
        "analysis": -40,
        "episode": -25,
        "classical guitar": -20,
    }
    for word, penalty in penalties.items():
        if word in text and word not in q:
            score += penalty

    if "official audio" in text or "(audio)" in text or " audio" in text:
        score += 25
    if "official music video" in text:
        score += 8
    if artist not in _GENERIC_ARTISTS:
        score += 8
    elif provider == "youtube":
        score -= 25

    duration_ms = int(track.get("duration_ms") or 0)
    if not duration_ms:
        score -= 5
    if duration_ms:
        if duration_ms < 45000:
            score -= 300
        elif duration_ms > 20 * 60 * 1000:
            score -= 100
        elif duration_ms > 15 * 60 * 1000:
            score -= 40
        else:
            score += 5
    if len(title) > 80:
        score -= 40
    if track.get("artwork"):
        score += 3
    return score


# Приоритет источника для воспроизведения: быстрые прямые CDN — выше.
_PLAYBACK_PREFERENCE = {
    "audius": 100,
    "dydki": 90,
    "archive": 70,
    "jiosaavn": 60,
    "jamendo": 60,
    "kuwo": 55,
    "ftu": 55,
    "soundcloud": 50,
    "openverse": 50,
    "ccmixter": 50,
    "commons": 50,
    "yandex": 45,
    "vk": 75,
    "youtube": 40,
}


def _prepare_candidate(raw_track: dict, query: str, idx: int) -> dict | None:
    """Нормализует кандидата; метаданные (не playable) оставляем как якоря."""
    track = dict(raw_track)
    track["_rank"] = idx
    if not track.get("playable", True):
        return track
    if track.get("provider") == "youtube":
        title = track.get("title") or ""
        artist = track.get("artist") or ""
        tokens = _norm_text(query).split()
        if not any(token in _norm_text(artist) for token in tokens):
            parts = re.split(r"\s*[-–—]\s+", title, maxsplit=1)
            if len(parts) == 2:
                left, right = parts[0].strip(), parts[1].strip()
                if left and right and len(left) <= 40:
                    track = dict(track, artist=left, title=right)
    duration_ms = int(track.get("duration_ms") or 0)
    if duration_ms and duration_ms < 45000:
        return None
    if not track.get("_artist_catalog") and _is_junk_track(track, query):
        return None
    return track


def _merge_organism(collected: list[dict], query: str, limit: int) -> list[dict]:
    """Сливает источники: дедуп по ID трека, ISRC и названию+исполнителю."""
    # 0) Один и тот же provider:id не должен попадать в выдачу дважды.
    unique_collected: list[dict] = []
    id_index: dict[str, int] = {}
    for track in collected:
        tid = track_key(track)
        if tid and tid in id_index:
            existing = unique_collected[id_index[tid]]
            if track.get("_artist_catalog") and not existing.get("_artist_catalog"):
                existing["_artist_catalog"] = True
                existing["_artist_id"] = track.get("_artist_id")
                if track.get("_artist_catalog_rank") is not None:
                    existing["_artist_catalog_rank"] = track.get("_artist_catalog_rank")
            elif track.get("_artist_catalog") and existing.get("_artist_catalog"):
                ranks = [
                    int(v) for v in (existing.get("_artist_catalog_rank"), track.get("_artist_catalog_rank"))
                    if v is not None
                ]
                if ranks:
                    existing["_artist_catalog_rank"] = min(ranks)
            continue
        if tid:
            id_index[tid] = len(unique_collected)
        unique_collected.append(track)
    collected = unique_collected
    # 1) Переносим ISRC с метаданных на играбельные дубли.
    anchors: dict[str, str] = {}
    for track in collected:
        if not track.get("playable", True) and track.get("isrc"):
            anchors.setdefault(_track_identity(track), track["isrc"])
    for track in collected:
        if track.get("playable", True) and not track.get("isrc"):
            isrc = anchors.get(_track_identity(track))
            if isrc:
                track["isrc"] = isrc

    # 2) Группировка: ISRC приоритетнее, иначе title+artist.
    groups: dict[str, list[dict]] = {}
    order: list[str] = []
    for track in collected:
        isrc = str(track.get("isrc") or "").strip().upper()
        key = f"isrc:{isrc}" if isrc else "id:" + _track_identity(track)
        if key not in groups:
            groups[key] = []
            order.append(key)
        groups[key].append(track)

    # 3) Лучший играбельный представитель + обогащение метаданными.
    merged_out: list[dict] = []
    for key in order:
        group = groups[key]
        playable = [t for t in group if t.get("playable", True)]
        if not playable:
            continue
        # Relevance must dominate provider preference. Previously a provider with
        # a high playback weight could win even when its result poorly matched
        # the query, surfacing unrelated tracks from compilations/albums.
        best = max(
            playable,
            key=lambda t: (
                _score_track(t, query),
                _PLAYBACK_PREFERENCE.get(str(t.get("provider") or ""), 0),
                _PROVIDER_WEIGHT.get(str(t.get("provider") or ""), 0),
                -int(t.get("_rank") or 0),
            ),
        )
        merged = dict(best)
        for src in group:
            if src is best:
                continue
            for field in ("isrc", "album", "year", "genre", "artwork"):
                if not merged.get(field) and src.get(field):
                    merged[field] = src[field]
            if not merged.get("popularity") and src.get("popularity"):
                merged["popularity"] = src["popularity"]
        catalog_srcs = [src for src in group if src.get("_artist_catalog")]
        if catalog_srcs:
            merged["_artist_catalog"] = True
            merged["_artist_id"] = catalog_srcs[0].get("_artist_id")
            ranks = [
                int(src.get("_artist_catalog_rank"))
                for src in catalog_srcs if src.get("_artist_catalog_rank") is not None
            ]
            if ranks:
                merged["_artist_catalog_rank"] = min(ranks)
        merged_out.append(merged)

    merged_out.sort(key=lambda t: -_score_track(t, query))

    # 4) Финальный дедуп по title+artist (на случай разных ISRC/пустых).
    out: list[dict] = []
    seen: set[str] = set()
    for track in merged_out:
        identity = _track_identity(track)
        if identity in seen:
            continue
        seen.add(identity)
        out.append(track)
        if len(out) >= limit:
            break
    return out


async def _search_inflight(query: str, limit: int) -> dict:
    """Единый in-flight поиск: возвращает {tracks, meta} для web и бота."""
    normalized = " ".join(str(query).casefold().split())
    key = (normalized, int(limit))
    task = _SEARCH_INFLIGHT.get(key)
    if task is None:
        task = asyncio.create_task(search_all_detailed(query, limit))
        _SEARCH_INFLIGHT[key] = task

        def cleanup(done):
            if _SEARCH_INFLIGHT.get(key) is done:
                _SEARCH_INFLIGHT.pop(key, None)
            if not done.cancelled():
                try:
                    done.exception()
                except Exception:
                    pass

        task.add_done_callback(cleanup)
    return await asyncio.shield(task)


async def _search_all_shared(query: str, limit: int) -> list[dict]:
    """Объединяет одновременные одинаковые поиски в одну задачу (список треков)."""
    result = await _search_inflight(query, limit)
    return result.get("tracks") or []


async def _search_all_shared_detailed(query: str, limit: int) -> dict:
    """То же in-flight объединение, но с metadata артиста/каталога."""
    return await _search_inflight(query, limit)


def _search_executor(provider_name: str) -> ThreadPoolExecutor:
    """Отдельный пул на провайдера: зависший сервис не блокирует остальные."""
    name = provider_name or "unknown"
    pool = _SEARCH_PROVIDER_EXECUTORS.get(name)
    if pool is None:
        pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix=f"search-{name}")
        _SEARCH_PROVIDER_EXECUTORS[name] = pool
    return pool


def _provider_cooldown_remaining(provider_name: str) -> float:
    if not provider_name:
        return 0.0
    return max(0.0, _SEARCH_PROVIDER_FAIL_UNTIL.get(provider_name, 0.0) - time.monotonic())


def _mark_provider_failure(provider_name: str, timeout: bool = False) -> None:
    if not provider_name:
        return
    cooldown = SEARCH_PROVIDER_TIMEOUT_COOLDOWN if timeout else SEARCH_PROVIDER_COOLDOWN
    _SEARCH_PROVIDER_FAIL_UNTIL[provider_name] = time.monotonic() + max(1.0, float(cooldown))


def _provider_search_detailed(provider, query: str, limit: int) -> dict:
    detailed = getattr(provider, "search_detailed", None)
    if callable(detailed):
        result = detailed(query, limit)
        if isinstance(result, dict):
            return {
                "tracks": result.get("tracks") or [],
                "meta": result.get("meta") if isinstance(result.get("meta"), dict) else None,
            }
    tracks = provider.search(query, limit)
    return {"tracks": tracks or [], "meta": None}


async def search_all_detailed(query: str, limit: int = RESULTS_LIMIT) -> dict:
    """Параллельный поиск, слияние, ранжирование и метаданные каталога артиста."""
    providers = list(PROVIDERS.values())
    if not providers:
        return {"tracks": [], "meta": {"kind": "tracks", "artist": None, "complete": False}}
    started = time.monotonic()
    per = max(12, min(limit, 50))
    hard = max(
        2.0, ORGANISM_HARD_DEADLINE, YANDEX_CATALOG_BUDGET + 1.2,
    )
    if int(limit) > 50:
        hard = max(hard, WEB_SEARCH_HARD_DEADLINE)
    soft = max(0.5, min(ORGANISM_SOFT_DEADLINE, hard))

    tasks: dict[asyncio.Task, object] = {}
    loop = asyncio.get_running_loop()
    skipped: list[str] = []
    for provider in providers:
        if getattr(provider, "search_enabled", True) is False:
            continue
        pname = getattr(provider, "name", "?")
        if _provider_cooldown_remaining(pname) > 0:
            # Провайдер недавно упал: не тратим на него бюджет запроса.
            skipped.append(pname)
            continue
        detailed_provider = callable(getattr(provider, "search_detailed", None))
        provider_limit = max(limit, per) if detailed_provider else per
        task = asyncio.create_task(asyncio.wait_for(
            loop.run_in_executor(
                _search_executor(pname),
                _provider_search_detailed, provider, query, provider_limit,
            ),
            timeout=hard,
        ))
        tasks[task] = provider

    def _empty_result() -> dict:
        return {
            "tracks": [],
            "meta": {
                "kind": "tracks", "artist": None, "complete": False,
                "failed": sorted(set(skipped)), "timed_out": [],
                "skipped": sorted(set(skipped)),
            },
        }

    if not tasks:
        return _empty_result()

    collected: list[dict] = []
    provider_meta: dict[str, dict] = {}
    failed: list[str] = list(skipped)
    timed_out: list[str] = []

    def _take(done) -> None:
        for task in done:
            provider = tasks[task]
            pname = getattr(provider, "name", "?")
            try:
                result = task.result()
            except Exception as e:
                failed.append(pname)
                is_timeout = _is_timeout_error(e)
                if is_timeout:
                    timed_out.append(pname)
                _mark_provider_failure(pname, timeout=is_timeout)
                log.warning("%s: поиск не удался: %s", pname, e)
                continue
            _SEARCH_PROVIDER_FAIL_UNTIL.pop(pname, None)
            if isinstance(result, dict):
                raw_tracks = result.get("tracks") or []
                meta = result.get("meta")
                if isinstance(meta, dict):
                    provider_meta[pname] = meta
            else:
                raw_tracks = result or []
            for idx, raw_track in enumerate(raw_tracks):
                candidate = _prepare_candidate(raw_track, query, idx)
                if candidate is not None:
                    collected.append(candidate)

    done, pending = await asyncio.wait(tasks.keys(), timeout=soft)
    _take(done)

    def _pending_has_detailed(pend) -> bool:
        for task in pend:
            provider = tasks[task]
            if callable(getattr(provider, "search_detailed", None)):
                if getattr(provider, "name", "") == "yandex":
                    return True
        return False

    playable = sum(1 for t in collected if t.get("playable", True))
    need = max(6, min(int(limit), 12))
    deadline = started + hard
    grace_deadline = min(deadline, started + soft + max(0.1, YANDEX_EARLY_GRACE))
    early_enough = False
    while pending:
        now = time.monotonic()
        left = deadline - now
        if left <= 0:
            break
        if playable >= need:
            if _pending_has_detailed(pending):
                grace_left = grace_deadline - now
                if grace_left <= 0:
                    early_enough = True
                    break
                wait_timeout = min(0.25, left, grace_left)
            else:
                early_enough = True
                break
        else:
            wait_timeout = min(0.25, left)
        done2, pending = await asyncio.wait(
            pending, timeout=max(0.02, wait_timeout),
            return_when=asyncio.FIRST_COMPLETED,
        )
        if done2:
            _take(done2)
            playable = sum(1 for t in collected if t.get("playable", True))
    for task in pending:
        provider = tasks[task]
        pname = getattr(provider, "name", "?")
        if _pending_has_detailed([task]):
            provider_meta.setdefault(pname, {})
        if not task.done():
            failed.append(pname)
            timed_out.append(pname)
            if not early_enough:
                _mark_provider_failure(pname, timeout=True)
        task.cancel()

    yandex_meta = provider_meta.get("yandex") or {}
    artist_meta = yandex_meta.get("artist") if isinstance(yandex_meta, dict) else None
    meta: dict = {
        "kind": (yandex_meta.get("kind") or "tracks") if yandex_meta else "tracks",
        "artist": artist_meta,
        "complete": False,
        "timed_out": sorted(set(timed_out)),
        "failed": sorted(set(failed)),
        "skipped": sorted(set(skipped)),
    }

    # Точный артист: оставляем его каталог и совпадающие треки других
    # провайдеров (для быстрого воспроизведения), отсекая общий шум.
    if meta["kind"] == "artist" and isinstance(artist_meta, dict):
        catalog_tracks = [t for t in collected if t.get("_artist_catalog")]
        if catalog_tracks:
            names = [artist_meta.get("name") or "", artist_meta.get("matched_name") or ""]
            names.extend(artist_meta.get("aliases") or [])
            names = [n for n in dict.fromkeys(str(x) for x in names if str(x or "").strip())]
            filtered = [
                t for t in collected
                if t.get("_artist_catalog") or _artist_matches_track(t.get("artist"), names)
            ]
            if len(filtered) >= len(catalog_tracks):
                collected = filtered
        meta["complete"] = bool(artist_meta.get("catalog_complete"))
        meta["limited_reason"] = artist_meta.get("limited_reason")
    else:
        meta["complete"] = not timed_out and not failed
        meta["limited_reason"] = "provider_timeout" if timed_out else None

    if not collected:
        return {"tracks": [], "meta": meta}
    merged = _merge_organism(collected, query, limit)
    meta["shown"] = len(merged)
    return {"tracks": merged, "meta": meta}


async def search_all(query: str, limit: int = RESULTS_LIMIT) -> list[dict]:
    """Совместимый wrapper: возвращает только список треков."""
    result = await search_all_detailed(query, limit)
    return result.get("tracks") or []


def _tracks_by_ids_sync(keys: list[str], rows: list[dict] | None = None) -> list[dict]:
    """Ключи 'provider:id' -> свежие треки (сгруппировано по провайдерам)."""
    hints: dict[str, dict] = {}
    for row in rows or []:
        key = row.get("track_id")
        if key:
            hints[str(key)] = row
    grouped: dict[str, list[str]] = {}
    for key in keys:
        provider, native = _split_key(key)
        grouped.setdefault(provider, []).append(native)
    found: list[dict] = []
    for provider_name, native_ids in grouped.items():
        provider = PROVIDERS.get(provider_name)
        if provider is None:
            continue
        get_for_row = getattr(provider, "get_track_for_row", None)
        try:
            if get_for_row is not None:
                for native in native_ids:
                    hint = hints.get(f"{provider_name}:{native}")
                    track = get_for_row(native, hint) if hint else provider.get_track(native)
                    if track:
                        found.append(track)
            else:
                found.extend(provider.get_tracks(native_ids))
        except Exception as e:
            log.info("%s get_tracks failed: %s", provider_name, e)
    by_key = {track_key(t): t for t in found}
    return [by_key[key] for key in keys if key in by_key]


def _direct_link_sync(track: dict) -> str | None:
    """Прямая mp3-ссылка для инлайн-результата (Telegram качает сам)."""
    if str(track.get("ext") or "mp3").lower() != "mp3":
        return None
    key = track_key(track)
    if not key:
        return None
    cached = LINK_CACHE.get(key)
    if cached and time.time() - cached[1] < LINK_CACHE_TTL:
        return cached[0]
    link = track.get("download_url") or track.get("stream_url")
    provider = PROVIDERS.get(track.get("provider") or "audius")
    if not link and provider is not None:
        link = provider.resolve_stream(track)
    if link:
        _cache_put(LINK_CACHE, key, link, LINK_CACHE_TTL)
    return link


def _looks_like_audio(data: bytes) -> bool:
    return data.startswith((b"ID3", b"\xff\xfb", b"\xff\xf3", b"\xff\xf2", b"\xff\xf1"))


def _http_download(url: str, dst: Path, headers: dict | None = None,
                   proxies: dict | None = None) -> None:
    req_headers = {"User-Agent": "ymusic_bot/2.0"}
    if headers:
        req_headers.update(headers)
    timeout = max(1.0, HTTP_DOWNLOAD_TIMEOUT)
    deadline = time.monotonic() + timeout
    connect_timeout = min(8.0, timeout)
    with requests.get(
        url,
        stream=True,
        timeout=(connect_timeout, timeout),
        allow_redirects=True,
        headers=req_headers,
        proxies=proxies,
    ) as resp:
        resp.raise_for_status()
        ctype = (resp.headers.get("Content-Type") or "").lower()
        first = b""
        with dst.open("wb") as fh:
            for chunk in resp.iter_content(chunk_size=256 * 1024):
                if time.monotonic() > deadline:
                    raise TimeoutError(f"HTTP download timed out after {timeout:.0f}s")
                if not chunk:
                    continue
                if not first:
                    first = chunk
                    if ctype and not any(x in ctype for x in ("audio", "octet-stream", "mpeg", "ogg", "flac", "wav")):
                        if not _looks_like_audio(first):
                            raise ProviderError(f"неожиданный Content-Type: {ctype}")
                fh.write(chunk)
        if not first:
            raise ProviderError("пустой ответ от CDN")


def _kill_process_group(proc) -> None:
    """Убивает дочерний процесс и всех его потомков (ffmpeg/yt-dlp)."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    except Exception:
        try:
            proc.kill()
        except Exception:
            pass


def _run_process_group(
    cmd: list[str], timeout: float,
    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
) -> subprocess.CompletedProcess:
    """Popen в отдельной сессии: по таймауту умирает вся группа процессов."""
    proc = subprocess.Popen(
        cmd, stdin=subprocess.DEVNULL, stdout=stdout, stderr=stderr,
        start_new_session=True,
    )
    try:
        out, err = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _kill_process_group(proc)
        try:
            proc.communicate(timeout=2)
        except Exception:
            pass
        raise
    return subprocess.CompletedProcess(cmd, proc.returncode, out, err)


def _ffmpeg_to_mp3(src: str | Path, dst: Path, user_agent: str | None = None) -> None:
    """Конвертирует m4a/mp4/HLS в mp3 (JioSaavn, SoundCloud, VK m3u8)."""
    if shutil.which("ffmpeg") is None:
        raise ProviderError("ffmpeg не установлен — не могу конвертировать аудио")
    cmd = ["ffmpeg", "-y", "-loglevel", "error"]
    if user_agent:
        cmd += ["-user_agent", user_agent]
    cmd += ["-i", str(src), "-vn", "-c:a", "libmp3lame", "-b:a", "192k", str(dst)]
    try:
        proc = _run_process_group(cmd, FFMPEG_TIMEOUT)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"ffmpeg timed out after {FFMPEG_TIMEOUT:.0f}s") from exc
    if proc.returncode != 0:
        err = (proc.stderr or b"").decode("utf-8", "replace").strip().replace("\n", " ")[-300:]
        raise ProviderError(f"ffmpeg failed: {err or f'code {proc.returncode}'}")


def _ensure_mp3(path: Path) -> None:
    """Если скачался не MP3 (например m4a-превью), перекодируем на месте."""
    try:
        head = path.open("rb").read(12)
    except OSError:
        return
    if _looks_like_audio(head):
        return
    tmp = path.with_suffix(".src")
    path.replace(tmp)
    try:
        _ffmpeg_to_mp3(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def _audio_kind(path: Path) -> str:
    """Определяет контейнер загруженного файла по первым байтам."""
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return "mp3"
    if head.startswith(b"\x1a\x45\xdf\xa3"):
        return "webm"
    if b"ftyp" in head[:16] or b"moov" in head[:16]:
        return "m4a"
    if _looks_like_audio(head):
        return "mp3"
    return "mp3"


def _ensure_downloaded_extension(dst: Path) -> Path:
    """Если скачался m4a/webm, переименовывает файл под правильное расширение."""
    kind = _audio_kind(dst)
    if kind in ("m4a", "webm") and dst.suffix.lower() != f".{kind}":
        target = dst.with_suffix(f".{kind}")
        try:
            os.replace(dst, target)
            return target
        except OSError:
            return dst
    return dst


def _download_content_type(path: Path | str) -> str:
    suffix = Path(str(path)).suffix.lower()
    if suffix == ".m4a":
        return "audio/mp4"
    if suffix == ".webm":
        return "audio/webm"
    return "audio/mpeg"


_FAST_ALT_CACHE: dict[str, tuple[dict | None, float]] = {}
_FAST_ALT_TTL = 30 * 60
_FAST_ALT_FAIL_TTL = 60


def _valid_alt_track(original: dict, alt: dict | None) -> bool:
    """Проверяет, что fallback — та же песня и длительность в допуске."""
    if not isinstance(alt, dict) or not alt.get("id"):
        return False
    if str(original.get("provider") or "") == "dydki":
        return False
    want_title = _norm_text(original.get("title"))
    got_title = _norm_text(alt.get("title"))
    if not want_title or not got_title:
        return False
    if want_title != got_title:
        ratio = difflib.SequenceMatcher(None, want_title, got_title).ratio()
        if ratio < 0.84 and want_title not in got_title and got_title not in want_title:
            return False
    want_artist = _norm_text(artists_of(original))
    got_artist = _norm_text(artists_of(alt))
    if want_artist and got_artist and want_artist not in {"unknown", "unknown artist", "—"} and got_artist not in {"unknown", "unknown artist", "—"}:
        if not (_artist_matches_track(got_artist, [want_artist]) or _artist_matches_track(want_artist, [got_artist])):
            overlap = set(want_artist.split()) & set(got_artist.split())
            if not overlap:
                return False
    want_dur = int(original.get("duration_ms") or 0)
    got_dur = int(alt.get("duration_ms") or 0)
    if want_dur:
        if not got_dur or abs(want_dur - got_dur) > FAST_ALT_DURATION_TOLERANCE_MS:
            return False
    elif got_dur and got_dur < 45000:
        return False
    return True


def _fast_alt_sync(track: dict) -> dict | None:
    """Быстрый MP3-дубль из Dydki только после проверки названия/артиста/длительности."""
    provider = str(track.get("provider") or "")
    if not provider or provider == "dydki":
        return None
    if os.getenv("FAST_DOWNLOAD_ALT", "1") in ("0", "false", "no", ""):
        return None
    client = PROVIDERS.get("dydki")
    if client is None:
        return None
    title = str(track.get("title") or "").strip()
    artist = artists_of(track)
    if not title:
        return None
    key = f"{_norm_text(artist)}|{_norm_text(title)}|{int(track.get('duration_ms') or 0)}"
    cached = _FAST_ALT_CACHE.get(key)
    if cached:
        value, ts = cached
        if value is not None and time.time() - ts < _FAST_ALT_TTL:
            return value
        if value is None and time.time() - ts < _FAST_ALT_FAIL_TTL:
            return None
    row = {
        "title": title,
        "artist": artist,
        "duration_ms": int(track.get("duration_ms") or 0),
    }
    started = time.monotonic()
    try:
        alt = client.get_track_for_row("", row)
    except Exception as e:
        log.info("fast alt lookup failed in %.2fs: %s", time.monotonic() - started, e)
        alt = None
    if alt and not _valid_alt_track(track, alt):
        log.info(
            "fast alt rejected: %s (duration %sms vs %sms)",
            title[:60], alt.get("duration_ms"), track.get("duration_ms"),
        )
        alt = None
    _FAST_ALT_CACHE[key] = (alt, time.time())
    if alt:
        log.info(
            "fast alt: %s -> dydki %s (%.2fs)",
            title[:60], alt.get("id"), time.monotonic() - started,
        )
    else:
        log.info("fast alt: no valid match for %s (%.2fs)", title[:60], time.monotonic() - started)
    return alt


# Пусто = дефолтный выбор yt-dlp (самый надёжный). Список — доп. попытки.
_YTDLP_CLIENTS = tuple(
    c.strip() for c in os.getenv("YTDLP_CLIENTS", "").split(",") if c.strip()
) or ("",)


def _ytdlp_download_client(url: str, dst: Path, client: str) -> None:
    if shutil.which(YTDLP_BIN) is None:
        raise ProviderError("yt-dlp не установлен")
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix=".ytdl_", dir=str(dst.parent)))
    try:
        outtmpl = str(tmpdir / "audio.%(ext)s")
        cmd = [
            YTDLP_BIN, "--no-warnings", "--no-playlist", "--force-overwrites", "--no-part",
            "--force-ipv4", "--concurrent-fragments", "8",
            "--retries", "3", "--fragment-retries", "3",
        ]
        if client:
            cmd += ["--extractor-args", f"youtube:player_client={client}"]
        cmd += [
            "-f", "251/140/bestaudio",
            "-o", outtmpl, url,
        ]
        try:
            proc = _run_process_group(cmd, YTDLP_TIMEOUT)
        except subprocess.TimeoutExpired as exc:
            raise TimeoutError(f"yt-dlp timed out after {YTDLP_TIMEOUT:.0f}s") from exc
        if proc.returncode != 0:
            err = (proc.stderr or b"").decode("utf-8", "replace").strip().replace("\n", " ")[-300:]
            raise ProviderError(f"yt-dlp failed: {err or f'code {proc.returncode}'}")
        produced = sorted(tmpdir.glob("audio.*"))
        if not produced:
            raise ProviderError("yt-dlp: файл не создан")
        src = produced[0]
        if src.stat().st_size <= 1024:
            raise ProviderError("yt-dlp: пустой файл")
        os.replace(src, dst)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


def _ytdlp_download(url: str, dst: Path) -> None:
    """Скачивает трек с YouTube, перебирая player_client, атомарно кладёт в кэш."""
    if shutil.which(YTDLP_BIN) is None:
        raise ProviderError("yt-dlp не установлен")
    try:
        dst.unlink(missing_ok=True)
    except OSError:
        pass
    last_err: Exception | None = None
    for client in _YTDLP_CLIENTS:
        try:
            _ytdlp_download_client(url, dst, client)
            if dst.exists() and dst.stat().st_size > 1024:
                log.info(
                    "yt-dlp: скачано через client=%s (%s байт)", client, dst.stat().st_size,
                )
                return
        except Exception as e:
            last_err = e
            log.info("yt-dlp client=%s не сработал: %s", client, e)
            if _is_timeout_error(e):
                raise TimeoutError(f"yt-dlp: таймаут ({e})") from e
    raise ProviderError(f"yt-dlp: не удалось скачать ({last_err})")


def _youtube_video_id(value) -> str:
    text = str(value or "").strip()
    if _YOUTUBE_ID_RE.fullmatch(text):
        return text
    if ":" in text and "/" not in text:
        _, native = _split_key(text)
        if _YOUTUBE_ID_RE.fullmatch(native):
            return native
    match = re.search(
        r"(?:[?&]v=|youtu\.be/|/shorts/|/embed/)([A-Za-z0-9_-]{11})", text,
    )
    return match.group(1) if match else ""


def _download_sync(track: dict, dst: Path, refresh: bool = False) -> None:
    """Один проход скачивания с логом длительности resolve/transfer и причин сбоя."""
    total_started = time.monotonic()
    resolve_s = 0.0
    transfer_s = 0.0
    mode = "unknown"
    label = str(track.get("key") or track.get("id") or "?")
    provider_name = str(track.get("provider") or "?")
    try:
        url = None if refresh else (track.get("download_url") or track.get("stream_url"))
        if not url:
            r_started = time.monotonic()
            provider = PROVIDERS.get(track.get("provider") or "audius")
            if provider is not None:
                url = provider.resolve_stream(track)
            resolve_s = time.monotonic() - r_started
        if not url:
            raise MusicError("нет ссылки на поток")
        t_started = time.monotonic()
        if track.get("provider") == "youtube":
            video_id = (
                _youtube_video_id(track.get("id"))
                or _youtube_video_id(_split_key(str(track.get("key") or ""))[1])
                or _youtube_video_id(url)
            )
            invidious = _get_invidious_client()
            if video_id and callable(getattr(invidious, "download_audio", None)):
                mode = "invidious"
                try:
                    invidious.download_audio(video_id, dst, force=bool(refresh))
                except Exception as inv_exc:
                    log.info(
                        "invidious download failed track=%s: %s; fallback yt-dlp",
                        label, inv_exc,
                    )
                    dst.unlink(missing_ok=True)
                    mode = "ytdlp"
                    if shutil.which(YTDLP_BIN) is None:
                        raise inv_exc
                    _ytdlp_download(url, dst)
                else:
                    # Не конвертируем через ffmpeg: на нагруженном хосте это
                    # занимает минуты. Отдаём m4a/webm напрямую, теги — mutagen.
                    pass
            else:
                mode = "ytdlp"
                _ytdlp_download(url, dst)
        else:
            is_vk = track.get("provider") == "vk"
            ext = str(track.get("ext") or "").lower()
            if ext in ("m3u8", "hls") or ".m3u8" in url.split("?", 1)[0].lower():
                mode = "ffmpeg_hls"
                _ffmpeg_to_mp3(url, dst, VK_USER_AGENT if is_vk else None)
            else:
                mode = "http"
                headers = {"User-Agent": VK_USER_AGENT} if is_vk else None
                proxies = None
                if track.get("provider") == "yandex":
                    client = PROVIDERS.get("yandex")
                    proxy = getattr(client, "download_proxy", lambda: None)()
                    if proxy:
                        proxies = {"http": proxy, "https": proxy}
                if track.get("provider") == "ccmixter":
                    headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                        "Referer": "https://ccmixter.org/",
                    }
                elif track.get("provider") == "commons":
                    headers = {
                        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 Chrome/124 Safari/537.36",
                        "Referer": "https://commons.wikimedia.org/",
                    }
                _http_download(url, dst, headers, proxies)
                _ensure_mp3(dst)
        transfer_s = time.monotonic() - t_started
        log.info(
            "download stage=ok track=%s provider=%s refresh=%s mode=%s resolve=%.2fs transfer=%.2fs total=%.2fs bytes=%s",
            label, provider_name, int(refresh), mode, resolve_s, transfer_s,
            time.monotonic() - total_started, dst.stat().st_size if dst.exists() else 0,
        )
    except Exception as exc:
        if not transfer_s:
            transfer_s = max(0.0, time.monotonic() - total_started - resolve_s)
        log.info(
            "download stage=fail track=%s provider=%s refresh=%s mode=%s resolve=%.2fs transfer=%.2fs total=%.2fs reason=%s",
            label, provider_name, int(refresh), mode, resolve_s, transfer_s,
            time.monotonic() - total_started, str(exc)[:180],
        )
        raise


def _to_jpeg(data: bytes) -> bytes | None:
    """Telegram и ID3 ждут JPEG; webp (FreeToUse) конвертируем через Pillow."""
    if len(data) < 12 or data[:4] != b"RIFF" or data[8:12] != b"WEBP":
        return data
    try:
        from PIL import Image
    except Exception:
        log.info("Pillow не установлен — webp-обложка пропущена")
        return None
    try:
        with Image.open(io.BytesIO(data)) as im:
            im = im.convert("RGB")
            im.thumbnail((320, 320))
            out = io.BytesIO()
            im.save(out, format="JPEG", quality=88)
            return out.getvalue()
    except Exception as e:
        log.info("webp->jpeg failed: %s", e)
        return None


def _cover_sync(track: dict, size: str = "480x480", timeout: float = 20) -> bytes | None:
    url = cover_url(track, size)
    if not url:
        return None
    proxies = None
    if track.get("provider") == "yandex":
        client = PROVIDERS.get("yandex")
        proxy = getattr(client, "download_proxy", lambda: None)()
        if proxy:
            proxies = {"http": proxy, "https": proxy}
    resp = requests.get(url, timeout=timeout, headers={"User-Agent": "ymusic_bot/2.0"}, proxies=proxies)
    resp.raise_for_status()
    return _to_jpeg(resp.content)


async def download_track(track: dict, dst: Path) -> Path:
    """Сначала исходный URL, затем (если не таймаут) refresh, затем проверенный Dydki."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    started = time.monotonic()
    label = str(track.get("key") or track.get("id") or "?")
    provider_name = str(track.get("provider") or "?")
    last_error: Exception | None = None
    skipped_refresh = False
    for refresh in (False, True):
        if refresh and skipped_refresh:
            break
        attempt_started = time.monotonic()
        try:
            await asyncio.to_thread(_download_sync, track, dst, refresh)
            if dst.exists() and dst.stat().st_size > 1024:
                actual = _ensure_downloaded_extension(dst)
                log.info(
                    "download done track=%s provider=%s source=selected refresh=%s elapsed=%.2fs",
                    label, provider_name, int(refresh), time.monotonic() - started,
                )
                return actual
            raise RuntimeError("пустой файл после скачивания")
        except Exception as e:
            last_error = e
            log.info(
                "provider download failed (refresh=%s) for %s in %.2fs: %s",
                refresh, label, time.monotonic() - attempt_started, e,
            )
            dst.unlink(missing_ok=True)
            if refresh is False and _is_timeout_error(e):
                skipped_refresh = True
                log.info("download retry skipped after timeout track=%s", label)

    # Только после неудачи выбранного провайдера ищем совместимый дубль;
    # _valid_alt_track проверяет название, исполнителя и длительность.
    alt_lookup_started = time.monotonic()
    try:
        alt = await asyncio.to_thread(_fast_alt_sync, track)
    except Exception as e:
        log.info("fast alt lookup failed in %.2fs: %s", time.monotonic() - alt_lookup_started, e)
        alt = None
    if alt is not None and not _valid_alt_track(track, alt):
        log.info("fast alt rejected by validation for %s", label)
        alt = None
    if alt is not None:
        alt_started = time.monotonic()
        try:
            await asyncio.to_thread(_download_sync, alt, dst)
            if dst.exists() and dst.stat().st_size > 1024:
                actual = _ensure_downloaded_extension(dst)
                log.info(
                    "download done track=%s provider=%s source=dydki_fallback lookup=%.2fs transfer=%.2fs total=%.2fs",
                    label, provider_name, time.monotonic() - alt_lookup_started,
                    time.monotonic() - alt_started, time.monotonic() - started,
                )
                return actual
            raise RuntimeError("пустой альтернативный файл")
        except Exception as e:
            last_error = e
            log.info("fast alt download failed for %s: %s", label, e)
            dst.unlink(missing_ok=True)

    log.info(
        "download failed track=%s provider=%s elapsed=%.2fs reason=%s",
        label, provider_name, time.monotonic() - started, str(last_error)[:180],
    )
    if last_error:
        raise RuntimeError("не удалось скачать трек") from last_error
    raise RuntimeError("не удалось скачать трек")


async def get_thumbnail(track: dict, dst: Path) -> Path | None:
    try:
        data = await asyncio.to_thread(_cover_sync, track, "480x480")
        if data and len(data) <= 200 * 1024:
            dst.write_bytes(data)
            return dst
    except Exception as e:
        log.info("cover failed: %s", e)
    return None


async def fetch_track_obj(row: dict, fast: bool = False) -> dict | None:
    """Строка БД -> короткий кэш метаданных провайдера."""
    key = str(row.get("track_id") or "")
    if not key:
        return None
    provider_name, native_id = _split_key(key)
    provider = PROVIDERS.get(provider_name)
    if provider is None:
        return None

    cache_key = f"{key}:{row.get('id', '')}"
    now = time.monotonic()
    cached = TRACK_META_CACHE.get(cache_key)
    if cached and now - cached[1] < TRACK_META_TTL:
        return dict(cached[0])
    if fast:
        minimal = getattr(provider, "minimal_track_for_row", None)
        if minimal is not None:
            try:
                track = await asyncio.to_thread(minimal, native_id, row)
            except Exception:
                track = None
            if track is not None:
                return dict(track)

    if len(TRACK_META_LOCKS) > _CAPS:
        for old_key, old_lock in list(TRACK_META_LOCKS.items()):
            if old_key != cache_key and not old_lock.locked():
                TRACK_META_LOCKS.pop(old_key, None)
            if len(TRACK_META_LOCKS) <= _CAPS:
                break

    lock = TRACK_META_LOCKS.setdefault(cache_key, asyncio.Lock())
    async with lock:
        now = time.monotonic()
        cached = TRACK_META_CACHE.get(cache_key)
        if cached and now - cached[1] < TRACK_META_TTL:
            return dict(cached[0])

        get_for_row = getattr(provider, "get_track_for_row", None)
        if get_for_row is not None:
            track = await asyncio.to_thread(get_for_row, native_id, row)
        else:
            track = await asyncio.to_thread(provider.get_track, native_id)
        if track is None:
            return None

        TRACK_META_CACHE[cache_key] = (dict(track), time.monotonic())
        if len(TRACK_META_CACHE) > _CAPS:
            cutoff = time.monotonic() - TRACK_META_TTL
            for cache_key_old, (_, ts) in list(TRACK_META_CACHE.items()):
                if ts < cutoff:
                    TRACK_META_CACHE.pop(cache_key_old, None)
            if len(TRACK_META_CACHE) > _CAPS:
                TRACK_META_CACHE.clear()
        return dict(track)


async def send_track_audio(bot: Bot, chat_id: int, row: dict, track=None, reply_to: int | None = None) -> bool:
    """Отправка MP3 по строке БД: мгновенно по file_id либо скачиванием.
    Возвращает True при успехе. track — готовый dict трека (если есть)."""
    # row может прийти урезанным (гарантируем поля из track, если он есть)
    if track is not None:
        row.setdefault("title", track.get("title") or "?")
        row.setdefault("artist", artists_of(track))
        row.setdefault("duration_ms", track.get("duration_ms") or 0)
    dur = human_duration(row.get("duration_ms") or 0)

    # 1) Мгновенная отправка закэшированным file_id
    if row.get("file_id"):
        try:
            await bot.send_audio(
                chat_id=chat_id,
                audio=row["file_id"],
                title=row.get("title") or "?",
                performer=row.get("artist") or "?",
                duration=(row.get("duration_ms") or 0) // 1000,
                caption=audio_caption(row.get("title") or "?", row.get("artist") or "?", dur, row["id"]),
                reply_to_message_id=reply_to,
            )
            return True
        except Exception as e:
            log.info("file_id отправка не прошла (%s), качаю заново", e)

    # 2) Скачиваем и отправляем файлом
    if track is None:
        track = await fetch_track_obj(row)
    if track is None:
        return False

    tmpdir = Path(tempfile.mkdtemp(prefix="ym_"))
    name = safe_name(f"{row.get('artist') or '?'} - {row.get('title') or '?'}")
    audio_path = tmpdir / f"{name}.mp3"
    thumb_path = tmpdir / "cover.jpg"
    try:
        download_result, thumb_result = await asyncio.gather(
            download_track(track, audio_path),
            get_thumbnail(track, thumb_path),
            return_exceptions=True,
        )
        if isinstance(download_result, BaseException):
            raise download_result
        actual_path = download_result if isinstance(download_result, Path) else audio_path
        if not actual_path.exists():
            actual_path = audio_path
        ext = actual_path.suffix.lstrip(".") or "mp3"
        thumb = None if isinstance(thumb_result, BaseException) else thumb_result
        if actual_path.stat().st_size > BOT_API_MAX:
            log.warning("трек id=%s больше 50 МБ", row["id"])
            return False
        msg = await bot.send_audio(
            chat_id=chat_id,
            audio=FSInputFile(actual_path, filename=f"{name}.{ext}"),
            thumbnail=FSInputFile(thumb) if thumb else None,
            title=row.get("title") or "?",
            performer=row.get("artist") or "?",
            duration=(row.get("duration_ms") or 0) // 1000,
            caption=audio_caption(row.get("title") or "?", row.get("artist") or "?", dur, row["id"]),
            reply_to_message_id=reply_to,
        )
        # Кэшируем file_id — в инлайне этот трек будет отдаваться мгновенно
        if msg and msg.audio and msg.audio.file_id:
            set_file_id(row["id"], msg.audio.file_id)
        return True
    finally:
        import shutil

        shutil.rmtree(tmpdir, ignore_errors=True)


# ====================== MINI APP ======================
# HTTP-часть живёт в том же процессе, что и polling: отдельный сервис не нужен.
# Nginx отдаёт её по https://airis-cm.ru/music/ (префикс /music/ срезается).

DOWNLOAD_META: dict[str, dict] = {}
DOWNLOADS_IN_FLIGHT: set[str] = set()
_RATE: dict[tuple[str, str], deque] = {}

_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,80}$")


def _client_ip(request: web.Request) -> str:
    forwarded = (request.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    return request.headers.get("X-Real-IP") or forwarded or request.remote or "?"


def _rate_limited(request: web.Request, bucket: str, limit: int, window: float = 60.0) -> bool:
    now = time.monotonic()
    key = (bucket, _client_ip(request))
    hits = _RATE.get(key)
    if hits is None:
        hits = deque()
        _RATE[key] = hits
    while hits and now - hits[0] >= window:
        hits.popleft()
    if len(hits) >= limit:
        return True
    hits.append(now)
    if len(_RATE) > 2048:
        for k, values in list(_RATE.items()):
            while values and now - values[0] >= window:
                values.popleft()
            if not values:
                _RATE.pop(k, None)
    return False


def _json_error(message: str, status: int = 400) -> web.Response:
    return web.json_response({"error": message}, status=status)


def _secure_delete(path: Path, passes: int = 1) -> None:
    """Перезаписать файл случайными байтами и удалить (без корзины и следов)."""
    try:
        if not path.exists() or not path.is_file():
            return
        size = path.stat().st_size
        with path.open("r+b", buffering=0) as fh:
            for _ in range(passes):
                fh.seek(0)
                left = size
                while left > 0:
                    chunk = min(1024 * 1024, left)
                    fh.write(os.urandom(chunk))
                    left -= chunk
                fh.flush()
                try:
                    os.fsync(fh.fileno())
                except OSError:
                    pass
        path.unlink(missing_ok=True)
    except FileNotFoundError:
        pass
    except Exception as e:
        log.info("secure_delete failed for %s: %s", path, e)
        try:
            path.unlink(missing_ok=True)
        except Exception:
            pass


def _cover_mime(data: bytes) -> str:
    if data.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "image/webp"
    return "image/jpeg"


_TRANSLIT = str.maketrans({
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "E",
    "Ж": "Zh", "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M",
    "Н": "N", "О": "O", "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U",
    "Ф": "F", "Х": "Kh", "Ц": "Ts", "Ч": "Ch", "Ш": "Sh", "Щ": "Shch",
    "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E", "Ю": "Yu", "Я": "Ya",
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "e",
    "ж": "zh", "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m",
    "н": "n", "о": "o", "п": "p", "р": "r", "с": "s", "т": "t", "у": "u",
    "ф": "f", "х": "kh", "ц": "ts", "ч": "ch", "ш": "sh", "щ": "shch",
    "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
})


def _ascii_filename(name: str) -> str:
    value = re.sub(r"[^A-Za-z0-9._ -]+", "_", name.translate(_TRANSLIT)).strip(" ._")
    value = re.sub(r"\s+", " ", value).strip()
    if not value:
        value = "track"
    suffix = Path(value).suffix.lower()
    if suffix not in (".mp3", ".m4a", ".webm"):
        value += ".mp3"
    return value[:180]


def _display_title(row: dict, track: dict | None) -> str:
    title = (row.get("title") or (track or {}).get("title") or "?").strip()
    return title or "?"


def _download_filename(row: dict, track: dict, ext: str = "mp3") -> str:
    artist = row.get("artist") or artists_of(track)
    ext = str(ext or "mp3").lstrip(".")
    return safe_name(f"{artist} - {_display_title(row, track)}") + f".{ext}"


def tag_mp3(path: Path, row: dict, track: dict) -> None:
    """Вшить в MP3 название, артиста, жанр, год и обложку (ID3v2.3)."""
    from mutagen.id3 import APIC, ID3, TALB, TCON, TDRC, TIT2, TPE1, TPE2

    title = _display_title(row, track)
    artist = row.get("artist") or artists_of(track)

    tags = ID3()
    tags.add(TIT2(encoding=3, text=title))
    tags.add(TPE1(encoding=3, text=artist))
    tags.add(TPE2(encoding=3, text=artist))
    if track.get("album"):
        tags.add(TALB(encoding=3, text=str(track["album"])))
    if track.get("genre"):
        tags.add(TCON(encoding=3, text=str(track["genre"])))
    if track.get("year"):
        tags.add(TDRC(encoding=3, text=str(track["year"])))

    try:
        cover = _cover_sync(track, "640x640", timeout=6)
    except Exception as e:
        log.info("cover for tags failed: %s", e)
        cover = None
    if cover and len(cover) <= 4 * 1024 * 1024:
        tags.add(APIC(encoding=3, mime=_cover_mime(cover), type=3, desc="Cover", data=cover))

    tags.save(str(path), v2_version=3, padding=lambda info: 2048)


def tag_m4a(path: Path, row: dict, track: dict) -> None:
    """Вшивает название, артиста, альбом и обложку в M4A (без ffmpeg)."""
    try:
        from mutagen.mp4 import MP4, MP4Cover
    except Exception:
        return
    try:
        audio = MP4(str(path))
        if audio.tags is None:
            audio.add_tags()
        title = _display_title(row, track)
        artist = row.get("artist") or artists_of(track)
        audio.tags["\xa9nam"] = [str(title)]
        audio.tags["\xa9ART"] = [str(artist)]
        audio.tags["aART"] = [str(artist)]
        if track.get("album"):
            audio.tags["\xa9alb"] = [str(track["album"])]
        if track.get("year"):
            audio.tags["\xa9day"] = [str(track["year"])]
        if track.get("genre"):
            audio.tags["\xa9gen"] = [str(track["genre"])]
        try:
            cover = _cover_sync(track, "640x640", timeout=6)
        except Exception as e:
            log.info("cover for m4a tags failed: %s", e)
            cover = None
        if cover and len(cover) <= 4 * 1024 * 1024:
            fmt = MP4Cover.FORMAT_PNG if cover.startswith(b"\x89PNG") else MP4Cover.FORMAT_JPEG
            audio.tags["covr"] = [MP4Cover(cover, imageformat=fmt)]
        audio.save()
    except Exception as e:
        log.info("m4a tag failed: %s", e)


def tag_audio(path: Path, row: dict, track: dict) -> None:
    """Тегирует MP3/M4A; для остальных контейнеров просто пропускает теги."""
    kind = _audio_kind(path)
    if kind == "m4a":
        tag_m4a(path, row, track)
    elif kind == "mp3":
        tag_mp3(path, row, track)


# ====================== WEBAPP AUTH ======================

def _session_key() -> bytes:
    material = WEBAPP_SESSION_SECRET or BOT_TOKEN
    if not material:
        material = "ymusic-local-auth-disabled"
    return hashlib.sha256(("ymusic-session:" + material).encode()).digest()


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _b64d(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * ((4 - len(text) % 4) % 4))


def _normalize_tg_user(data: dict) -> dict | None:
    try:
        uid = int(data.get("id"))
    except (TypeError, ValueError):
        return None
    if uid <= 0:
        return None
    photo = str(data.get("photo_url") or "").strip()
    if photo and not photo.startswith("https://"):
        photo = ""
    return {
        "id": uid,
        "first_name": str(data.get("first_name") or "").strip()[:128],
        "last_name": str(data.get("last_name") or "").strip()[:128],
        "username": str(data.get("username") or "").strip().lstrip("@")[:64],
        "photo_url": photo,
        "auth_date": int(data.get("auth_date") or 0),
    }


def _verify_webapp_init_data(raw: str) -> dict | None:
    if not BOT_TOKEN or not raw or len(raw) > 8192:
        return None
    try:
        pairs = parse_qsl(raw, keep_blank_values=True, strict_parsing=False)
    except Exception:
        return None
    data = dict(pairs)
    received = str(data.pop("hash", "") or "").lower()
    if not received:
        return None
    check_string = "\n".join(f"{k}={v}" for k, v in sorted(data.items()))
    secret = hmac.new(b"WebAppData", BOT_TOKEN.encode(), hashlib.sha256).digest()
    expected = hmac.new(secret, check_string.encode(), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected, received):
        return None
    try:
        auth_date = int(data.get("auth_date") or 0)
    except (TypeError, ValueError):
        return None
    if auth_date <= 0 or abs(time.time() - auth_date) > 7 * 24 * 60 * 60:
        return None
    try:
        user = json.loads(data.get("user") or "{}")
    except Exception:
        return None
    if not isinstance(user, dict):
        return None
    return _normalize_tg_user({**user, "auth_date": auth_date})


def _make_session_cookie(user: dict) -> str:
    payload = dict(user)
    payload["exp"] = int(time.time()) + WEBAPP_SESSION_TTL
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()
    sig = hmac.new(_session_key(), raw, hashlib.sha256).digest()
    return _b64e(raw) + "." + _b64e(sig)


def _session_user(request: web.Request) -> dict | None:
    raw = request.cookies.get(WEBAPP_SESSION_COOKIE) or ""
    if not raw or raw.count(".") != 1:
        return None
    body, sig = raw.split(".", 1)
    try:
        payload = _b64d(body)
        signature = _b64d(sig)
    except Exception:
        return None
    expected = hmac.new(_session_key(), payload, hashlib.sha256).digest()
    if not hmac.compare_digest(expected, signature):
        return None
    try:
        data = json.loads(payload.decode())
    except Exception:
        return None
    if not isinstance(data, dict) or int(data.get("exp") or 0) < time.time():
        return None
    data.pop("exp", None)
    return data


def _auth_json(user: dict, request: web.Request) -> web.Response:
    response = web.json_response({"ok": True, "user": user})
    secure = request.url.scheme == "https" or request.headers.get("X-Forwarded-Proto", "").lower() == "https"
    response.set_cookie(
        WEBAPP_SESSION_COOKIE,
        _make_session_cookie(user),
        max_age=WEBAPP_SESSION_TTL,
        httponly=True,
        samesite="Lax",
        secure=secure,
        path="/",
    )
    return response


def _telegram_api(method: str, params: dict | None = None):
    if not BOT_TOKEN:
        return None
    try:
        response = requests.get(
            f"https://api.telegram.org/bot{BOT_TOKEN}/{method}",
            params=params or {},
            timeout=(6, 20),
        )
        payload = response.json()
    except Exception as exc:
        log.info("Telegram API %s failed: %s", method, exc)
        return None
    if not isinstance(payload, dict) or not payload.get("ok"):
        return None
    return payload.get("result")


def _fetch_telegram_avatar(user_id: int) -> tuple[bytes, str] | None:
    now = time.time()
    cached = WEB_AVATAR_CACHE.get(int(user_id))
    if cached and now - cached[2] < WEB_AVATAR_TTL:
        return cached[0], cached[1]
    photos = _telegram_api("getUserProfilePhotos", {
        "user_id": int(user_id),
        "offset": 0,
        "limit": 1,
    })
    groups = (photos or {}).get("photos") or []
    if not groups:
        return None
    sizes = groups[0] if isinstance(groups[0], list) else []
    if not sizes:
        return None
    file_id = str((sizes[-1] or {}).get("file_id") or "")
    if not file_id:
        return None
    info = _telegram_api("getFile", {"file_id": file_id}) or {}
    file_path = str(info.get("file_path") or "")
    if not file_path:
        return None
    try:
        response = requests.get(
            f"https://api.telegram.org/file/bot{BOT_TOKEN}/{file_path}",
            timeout=(6, 20),
        )
        response.raise_for_status()
        body = response.content
        content_type = response.headers.get("Content-Type") or "image/jpeg"
    except Exception as exc:
        log.info("Telegram avatar download failed: %s", exc)
        return None
    if not body or len(body) > 5 * 1024 * 1024:
        return None
    WEB_AVATAR_CACHE[int(user_id)] = (body, content_type, now)
    return body, content_type


async def web_profile_avatar(request: web.Request) -> web.Response:
    user = _session_user(request)
    if user is None:
        return _json_error("Войдите через Telegram, чтобы открыть профиль.", 401)
    try:
        user_id = int(user.get("id"))
    except (TypeError, ValueError):
        return web.Response(status=404, text="Not found")
    avatar = await asyncio.to_thread(_fetch_telegram_avatar, user_id)
    if not avatar:
        return web.Response(status=404, text="Not found")
    return web.Response(
        body=avatar[0],
        content_type=avatar[1],
        headers={
            "Cache-Control": "private, max-age=21600",
            "X-Robots-Tag": "noindex, nofollow, noarchive",
        },
    )


async def web_auth_session(request: web.Request) -> web.Response:
    user = _session_user(request)
    return web.json_response({"authenticated": bool(user), "user": user})


async def web_auth_webapp(request: web.Request) -> web.Response:
    if _rate_limited(request, "auth", 20):
        return _json_error("Слишком много попыток входа.", 429)
    if not BOT_TOKEN:
        return _json_error("Авторизация временно недоступна.", 503)
    try:
        body = await request.json()
    except Exception:
        return _json_error("Некорректные данные входа.", 400)
    raw = str((body or {}).get("initData") or "")
    user = _verify_webapp_init_data(raw)
    if not user:
        return _json_error("Не удалось подтвердить вход через Telegram.", 401)
    log.info("Mini App: вход через initData, user=%s @%s", user["id"], user.get("username") or "-")
    return _auth_json(user, request)


async def web_auth_logout(request: web.Request) -> web.Response:
    response = web.json_response({"ok": True})
    response.del_cookie(WEBAPP_SESSION_COOKIE, path="/")
    return response


def _cleanup_login_codes() -> None:
    now = time.time()
    for code, entry in list(WEB_LOGIN_CODES.items()):
        if now - float(entry.get("ts") or 0) > WEB_LOGIN_CODE_TTL:
            WEB_LOGIN_CODES.pop(code, None)


async def web_auth_start(request: web.Request) -> web.Response:
    if _rate_limited(request, "authstart", 12):
        return _json_error("Слишком много попыток входа.", 429)
    _cleanup_login_codes()
    username = (BOT_USERNAME or "mp3ier_bot").lstrip("@")
    if not username:
        return _json_error("Telegram-бот ещё запускается.", 503)
    code = secrets.token_urlsafe(18)
    WEB_LOGIN_CODES[code] = {"ts": time.time(), "user": None}
    return web.json_response({
        "code": code,
        "url": f"https://t.me/{username}?start=login_{code}",
        "expires_in": WEB_LOGIN_CODE_TTL,
    })


async def web_auth_poll(request: web.Request) -> web.Response:
    if _rate_limited(request, "authpoll", 90):
        return _json_error("Слишком много запросов.", 429)
    code = (request.query.get("code") or "").strip()
    if not code or len(code) > 80:
        return _json_error("Неверный код входа.", 400)
    _cleanup_login_codes()
    entry = WEB_LOGIN_CODES.get(code)
    if not entry:
        return _json_error("Ссылка для входа устарела.", 404)
    user = entry.get("user")
    if not user:
        return web.json_response({"pending": True}, status=202)
    WEB_LOGIN_CODES.pop(code, None)
    log.info("Mini App: вход через Telegram deep-link, user=%s @%s", user["id"], user.get("username") or "-")
    return _auth_json(user, request)


def _web_track(track: dict, row: dict) -> dict:
    return {
        "id": row["id"],
        "title": row.get("title") or track.get("title") or "?",
        "version": track.get("version"),
        "artist": row.get("artist") or artists_of(track),
        "album": track.get("album"),
        "duration_ms": row.get("duration_ms") or 0,
        "duration": human_duration(row.get("duration_ms") or 0),
        "cover": cover_url(track, "480x480"),
        "provider": track.get("provider"),
        "src": track.get("provider"),
        "key": track.get("key") or f"{track.get('provider') or ''}:{track.get('id') or ''}",
        "genre": track.get("genre"),
        "isrc": track.get("isrc"),
    }


async def _compute_web_search(cache_key: str, query: str) -> dict:
    """Фоновый расчёт выдачи: доводит поиск и кэш до конца даже при обрыве клиента."""
    started = time.monotonic()
    result = await _search_all_shared_detailed(query, WEB_RESULTS_LIMIT)
    tracks = result.get("tracks") or []
    meta = result.get("meta") if isinstance(result.get("meta"), dict) else {
        "kind": "tracks", "artist": None, "complete": False,
    }
    if tracks:
        rows = ensure_tracks(tracks)
        results = [_web_track(t, r) for t, r in zip(tracks, rows)]
    else:
        results = []
    meta.setdefault("shown", len(results))
    payload = {
        "query": query,
        "results": results,
        "misspell": None,
        "total": len(results),
        "meta": meta,
    }
    elapsed = time.monotonic() - started
    artist_meta = meta.get("artist") if isinstance(meta.get("artist"), dict) else None
    log.info(
        "Mini App search q=%r elapsed=%.2fs results=%d kind=%s complete=%s catalog=%s/%s reason=%s failed=%s timed_out=%s",
        query[:80], elapsed, len(results), meta.get("kind"),
        meta.get("complete"), (artist_meta or {}).get("catalog_returned"),
        (artist_meta or {}).get("catalog_total"),
        meta.get("limited_reason") or (artist_meta or {}).get("limited_reason"),
        meta.get("failed"), meta.get("timed_out"),
    )
    # Пустую неполную выдачу (например, пока тяжёлые источники прогревались)
    # не кэшируем, иначе пользователь 5 минут видит «ничего не найдено».
    if results or meta.get("complete"):
        _cache_put(WEB_SEARCH_CACHE, cache_key, payload, SEARCH_CACHE_TTL)
    return payload


async def web_search(request: web.Request) -> web.Response:
    if _session_user(request) is None:
        return _json_error("Войдите через Telegram, чтобы открыть MP3ier.", 401)
    if _rate_limited(request, "search", 40):
        return _json_error("Слишком много запросов. Подождите минуту.", 429)
    if not PROVIDERS:
        return _json_error("Сервис ещё поднимается. Попробуйте через минуту.", 503)

    query = (request.query.get("q") or "").strip()[:140]
    if not query:
        return _json_error("Введите название трека или исполнителя.", 400)

    cache_key = " ".join(query.casefold().split())
    cached = _cache_get(WEB_SEARCH_CACHE, cache_key, SEARCH_CACHE_TTL)
    if cached is not None:
        return web.json_response(cached)

    task = _WEB_SEARCH_INFLIGHT.get(cache_key)
    if task is None or task.done():
        task = asyncio.create_task(_compute_web_search(cache_key, query))
        _WEB_SEARCH_INFLIGHT[cache_key] = task

        def _cleanup(done):
            if _WEB_SEARCH_INFLIGHT.get(cache_key) is done:
                _WEB_SEARCH_INFLIGHT.pop(cache_key, None)
            if not done.cancelled():
                try:
                    done.exception()
                except Exception:
                    pass

        task.add_done_callback(_cleanup)

    try:
        payload = await asyncio.shield(task)
    except AudiusAuthError:
        return _json_error("Ключ Audius API недействителен.", 502)
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("web search failed")
        return _json_error("Не удалось выполнить поиск. Попробуйте ещё раз.", 502)
    return web.json_response(payload)


async def web_wave(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram, чтобы слушать музыку.", 401)
    if _rate_limited(request, "wave", 20):
        return _json_error("Слишком много запросов. Подождите минуту.", 429)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Не удалось определить пользователя.", 401)
    cache_key = f"wave:{user_id}"
    cached = _cache_get(WEB_WAVE_CACHE, cache_key, 90)
    if cached is not None:
        return web.json_response(cached)
    if _wave_search_client() is None:
        return _json_error("Сервис ещё поднимается. Попробуйте через минуту.", 503)
    if not await asyncio.to_thread(_wave_available, user_id):
        return web.json_response({"results": [], "total": 0, "available": False})
    try:
        tracks = await asyncio.to_thread(_user_wave, user_id, 10)
    except Exception:
        log.exception("web wave failed")
        return _json_error("Не удалось включить волну. Попробуйте ещё раз.", 502)
    if not tracks:
        return web.json_response({"results": [], "total": 0, "available": True})
    rows = ensure_tracks(tracks)
    payload = {
        "results": [_web_track(t, r) for t, r in zip(tracks, rows)],
        "total": len(tracks),
        "available": True,
    }
    _cache_put(WEB_WAVE_CACHE, cache_key, payload, 90)
    return web.json_response(payload)


async def web_suggest(request: web.Request) -> web.Response:
    if _session_user(request) is None:
        return _json_error("Войдите через Telegram, чтобы искать музыку.", 401)
    if _rate_limited(request, "suggest", 90):
        return web.json_response({"suggestions": []})
    query = (request.query.get("q") or "").strip()[:80]
    if len(query) < 2:
        return web.json_response({"suggestions": []})
    cache_key = query.lower()
    cached = _cache_get(WEB_SUGGEST_CACHE, cache_key, 120)
    if cached is not None:
        return web.json_response(cached)
    items: list[str] = []
    order = ("youtube_web", "ytmusic", "verome", "invidious")
    candidates = [PROVIDERS.get(k) for k in order]
    candidates += [c for c in PROVIDERS.values() if c not in candidates]
    for client in candidates:
        if client is None:
            continue
        suggest = getattr(client, "suggest", None)
        if not callable(suggest):
            continue
        try:
            found = await asyncio.wait_for(
                asyncio.to_thread(suggest, query, 8), timeout=4,
            )
        except Exception as exc:
            log.info("web suggest via %s failed: %s", getattr(client, "name", "?"), exc)
            continue
        if found:
            items = list(found)
            break
    payload = {"suggestions": [str(x)[:120] for x in items if x][:8]}
    _cache_put(WEB_SUGGEST_CACHE, cache_key, payload, 120)
    return web.json_response(payload)


def _clean_lyrics(text: str) -> str:
    text = html.unescape(str(text or ""))
    text = re.sub(r"<[^>]+>", "\n", text)
    text = re.sub(r"^\[[a-zA-Z]+:[^\]]*\]\s*$", "", text, flags=re.MULTILINE)
    text = re.sub(r"\[\d{1,2}:\d{2}(?:[.:]\d{1,3})?\]", "", text)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    lines = [line.strip() for line in text.split("\n")]
    cleaned: list[str] = []
    for line in lines:
        if not line and (not cleaned or not cleaned[-1]):
            continue
        cleaned.append(line)
    return "\n".join(cleaned).strip()


def _lyrics_lrclib_get(artist: str, title: str) -> str:
    response = requests.get(
        "https://lrclib.net/api/get",
        params={"artist_name": artist, "track_name": title},
        timeout=7,
        headers={"User-Agent": "MP3ier/1.0", "Accept": "application/json"},
    )
    if response.status_code == 404:
        return ""
    response.raise_for_status()
    data = response.json() or {}
    return _clean_lyrics(data.get("plainLyrics") or data.get("syncedLyrics") or "")


def _lyrics_lrclib_search(artist: str, title: str) -> str:
    response = requests.get(
        "https://lrclib.net/api/search",
        params={"artist_name": artist, "track_name": title},
        timeout=8,
        headers={"User-Agent": "MP3ier/1.0", "Accept": "application/json"},
    )
    response.raise_for_status()
    items = response.json() or []
    if not isinstance(items, list):
        return ""
    for item in items[:8]:
        text = _clean_lyrics((item or {}).get("plainLyrics") or (item or {}).get("syncedLyrics") or "")
        if text:
            return text
    return ""


def _lyrics_ovh(artist: str, title: str) -> str:
    response = requests.get(
        f"https://api.lyrics.ovh/v1/{quote(artist, safe='')}/{quote(title, safe='')}",
        timeout=7,
        headers={"User-Agent": "MP3ier/1.0", "Accept": "application/json"},
    )
    if response.status_code == 404:
        return ""
    response.raise_for_status()
    return _clean_lyrics(str((response.json() or {}).get("lyrics") or ""))


def _lyrics_chartlyrics(artist: str, title: str) -> str:
    response = requests.get(
        "http://api.chartlyrics.com/apiv1.asmx/SearchLyricDirect",
        params={"artist": artist, "song": title},
        timeout=7,
        headers={"User-Agent": "MP3ier/1.0", "Accept": "application/xml"},
    )
    response.raise_for_status()
    root = ET.fromstring(response.text)
    text = root.findtext(".//{*}Lyric") or root.findtext(".//Lyric") or ""
    return _clean_lyrics(text)


def _lyrics_lyrist(artist: str, title: str) -> str:
    response = requests.get(
        f"https://lyrist.vercel.app/api/{quote(artist, safe='')}/{quote(title, safe='')}",
        timeout=7,
        headers={"User-Agent": "MP3ier/1.0", "Accept": "application/json"},
    )
    if response.status_code == 404:
        return ""
    response.raise_for_status()
    data = response.json() or {}
    return _clean_lyrics(data.get("lyrics") or data.get("plainLyrics") or "")


def _fetch_lyrics(artist: str, title: str) -> tuple[str, str]:
    artist = (artist or "").strip()
    title = (title or "").strip()
    if not artist or not title:
        return "", ""
    clean = re.sub(r"\s*[\(\[].*?[\)\]]", "", title).strip()
    short_artist = re.split(r"\s*(?:,|&|\bfeat\.?\b|\bft\.?\b)\s*", artist, maxsplit=1)[0].strip()
    candidates: list[tuple[str, str]] = [(artist, title)]
    if clean and clean != title:
        candidates.append((artist, clean))
    if short_artist and short_artist != artist:
        candidates.append((short_artist, clean or title))
    providers = (
        ("LRCLIB", _lyrics_lrclib_get),
        ("lyrics.ovh", _lyrics_ovh),
        ("LRCLIB search", _lyrics_lrclib_search),
        ("ChartLyrics", _lyrics_chartlyrics),
        ("Lyrist", _lyrics_lyrist),
    )
    for _artist, song in candidates[:3]:
        pool = ThreadPoolExecutor(max_workers=len(providers), thread_name_prefix="lyrics")
        futures = {
            pool.submit(func, artist, song): provider_name
            for provider_name, func in providers
        }
        try:
            for future in as_completed(futures, timeout=12):
                provider_name = futures[future]
                try:
                    text = future.result()
                except Exception as exc:
                    log.info("Lyrics %s failed for %s - %s: %s", provider_name, artist, song, str(exc)[:120])
                    continue
                if text:
                    for pending in futures:
                        pending.cancel()
                    return text, provider_name
        except Exception as exc:
            log.info("Lyrics parallel lookup failed for %s - %s: %s", artist, song, str(exc)[:120])
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
    return "", ""


async def web_lyrics(request: web.Request) -> web.Response:
    if _session_user(request) is None:
        return _json_error("Войдите через Telegram, чтобы открыть MP3ier.", 401)
    if _rate_limited(request, "lyrics", 30):
        return _json_error("Слишком много запросов. Подождите минуту.", 429)
    artist = (request.query.get("artist") or "").strip()[:120]
    title = (request.query.get("title") or "").strip()[:160]
    if not artist or not title:
        return _json_error("Не указан трек.", 400)
    cache_key = f"{artist.lower()}|{title.lower()}"
    cached = _cache_get(WEB_LYRICS_CACHE, cache_key, 86400)
    if cached is not None:
        return web.json_response(cached)
    try:
        lyrics, source = await asyncio.to_thread(_fetch_lyrics, artist, title)
    except Exception:
        log.exception("lyrics lookup failed")
        return _json_error("Не удалось загрузить текст песни.", 502)
    if not lyrics:
        return _json_error("Текст песни не найден.", 404)
    payload = {"lyrics": lyrics, "source": source or "multi"}
    _cache_put(WEB_LYRICS_CACHE, cache_key, payload, 86400)
    return web.json_response(payload)


def _jloads(value, default):
    try:
        return json.loads(value) if value else default
    except Exception:
        return default


def _mp3ier_defaults():
    return {"id": 0, "name": "", "username": "", "avatar": "", "seconds": 0, "likes": [], "playlists": [], "history": []}


def _get_mp3ier_user(user_id: int) -> dict | None:
    with _db_lock, db() as conn:
        row = conn.execute(
            "SELECT id, name, username, avatar, seconds, likes, playlists, history FROM mp3ier_users WHERE id=?",
            (user_id,),
        ).fetchone()
    if not row:
        return None
    return {
        "id": row[0],
        "name": row[1] or "",
        "username": row[2] or "",
        "avatar": row[3] or "",
        "seconds": row[4] or 0,
        "likes": _jloads(row[5], []),
        "playlists": _jloads(row[6], []),
        "history": _jloads(row[7], []),
    }


def _save_mp3ier_user(user_id, name, username, avatar, seconds, likes, playlists, history):
    now = int(time.time())
    with _db_lock, db() as conn:
        conn.execute(
            """INSERT INTO mp3ier_users (id,name,username,avatar,seconds,likes,playlists,history,updated)
               VALUES (?,?,?,?,?,?,?,?,?)
               ON CONFLICT(id) DO UPDATE SET
               name=excluded.name, username=excluded.username, avatar=excluded.avatar,
               seconds=excluded.seconds, likes=excluded.likes, playlists=excluded.playlists,
               history=excluded.history, updated=excluded.updated""",
            (
                user_id, name, username, avatar, seconds,
                json.dumps(likes, ensure_ascii=False),
                json.dumps(playlists, ensure_ascii=False),
                json.dumps(history, ensure_ascii=False), now,
            ),
        )


async def web_config(request: web.Request) -> web.Response:
    username = (BOT_USERNAME or "mp3ier_bot").lstrip("@")
    session = _session_user(request)
    wave_available = False
    if session is not None:
        try:
            wave_available = await asyncio.to_thread(
                _wave_available, int(session.get("id")),
            )
        except (TypeError, ValueError):
            wave_available = False
    return web.json_response({
        "app_name": "MP3ier",
        "bot_username": username,
        "bot_url": f"https://t.me/{username}" if username else "",
        "wave_available": wave_available,
    })


async def web_yt_health(request: web.Request) -> web.Response:
    """Статус YouTube-прокси и активных источников (без авторизации)."""
    ytdlp = shutil.which(YTDLP_BIN)
    version = ""
    if ytdlp:
        try:
            proc = await asyncio.to_thread(
                subprocess.run, [YTDLP_BIN, "--version"],
                capture_output=True, text=True, timeout=10,
            )
            version = (proc.stdout or "").strip()
        except Exception:
            version = ""
    active = sorted(
        name for name, provider in PROVIDERS.items()
        if getattr(provider, "search_enabled", True) is not False
    )
    return web.json_response({
        "ok": bool(active),
        "ytdlp_ok": bool(ytdlp),
        "ytdlp": version or YTDLP_BIN,
        "providers": active,
        "playback": sorted(
            name for name, provider in PROVIDERS.items()
            if getattr(provider, "search_enabled", True) is False
        ),
        "clients": list(_YTDLP_CLIENTS),
    })


def _mp3ier_track_shape(row) -> dict:
    return {
        "id": row[0],
        "title": row[1] or "?",
        "artist": row[2] or "",
        "cover": "",
        "dur": int(row[3] or 0),
    }


async def web_me(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram, чтобы открыть MP3ier.", 401)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Неверная сессия.", 401)
    name = str(session.get("first_name") or session.get("username") or user_id)
    username = str(session.get("username") or "")
    avatar = str(session.get("photo_url") or "")
    user = _get_mp3ier_user(user_id)
    if not user:
        user = _mp3ier_defaults()
        user.update({"id": user_id, "name": name, "username": username, "avatar": avatar})
        _save_mp3ier_user(user_id, name, username, avatar, 0, [], [], [])
    return web.json_response(user)


async def web_trending(request: web.Request) -> web.Response:
    if _rate_limited(request, "trending", 30):
        return _json_error("Слишком много запросов. Подождите минуту.", 429)
    with _db_lock, db() as conn:
        rows = conn.execute(
            "SELECT id, title, artist, duration_ms FROM audius_tracks ORDER BY hits DESC LIMIT 20"
        ).fetchall()
    return web.json_response([_mp3ier_track_shape(r) for r in rows])


async def web_like(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram.", 401)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Неверная сессия.", 401)
    try:
        body = await request.json()
    except Exception:
        return _json_error("Некорректные данные.", 400)
    track = body.get("track") or {}
    tid = track.get("id")
    if tid is None:
        return _json_error("Некорректный трек.", 400)
    user = _get_mp3ier_user(user_id) or _mp3ier_defaults()
    user["id"] = user_id
    user["name"] = str(session.get("first_name") or session.get("username") or user_id)
    user["username"] = str(session.get("username") or "")
    user["avatar"] = str(session.get("photo_url") or "")
    likes = user["likes"]
    found = next((i for i, x in enumerate(likes) if x.get("id") == tid), None)
    if found is None:
        likes.insert(0, track)
        liked = True
    else:
        likes.pop(found)
        liked = False
    user["likes"] = likes
    _save_mp3ier_user(user_id, user["name"], user["username"], user["avatar"], user["seconds"], likes, user["playlists"], user["history"])
    return web.json_response({"liked": liked})


async def web_listen(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram.", 401)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Неверная сессия.", 401)
    try:
        body = await request.json()
    except Exception:
        return _json_error("Некорректные данные.", 400)
    seconds = max(0, min(120, int(body.get("seconds") or 0)))
    track = body.get("track")
    user = _get_mp3ier_user(user_id) or _mp3ier_defaults()
    user["id"] = user_id
    user["name"] = str(session.get("first_name") or session.get("username") or user_id)
    user["username"] = str(session.get("username") or "")
    user["avatar"] = str(session.get("photo_url") or "")
    user["seconds"] = int(user["seconds"] or 0) + seconds
    if isinstance(track, dict):
        history = [t for t in (user["history"] or []) if t.get("id") != track.get("id")]
        history.insert(0, track)
        user["history"] = history[:30]
        genre = str(track.get("genre") or "").strip().lower()
        listen_key = track.get("key")
        if genre and listen_key:
            try:
                _record_listen(user_id, {
                    "key": str(listen_key),
                    "genre": genre,
                    "artist": track.get("artist") or "",
                    "title": track.get("title") or "",
                })
            except Exception:
                log.info("web_listen record genre failed")
    _save_mp3ier_user(user_id, user["name"], user["username"], user["avatar"], user["seconds"], user["likes"], user["playlists"], user["history"])
    return web.json_response({"seconds": user["seconds"]})


async def web_leaderboard(request: web.Request) -> web.Response:
    if _rate_limited(request, "leaderboard", 30):
        return _json_error("Слишком много запросов. Подождите минуту.", 429)
    with _db_lock, db() as conn:
        rows = conn.execute(
            "SELECT id, name, avatar, seconds FROM mp3ier_users"
            " WHERE seconds > 0 ORDER BY seconds DESC, updated DESC, id ASC LIMIT 50"
        ).fetchall()
    out = []
    for r in rows:
        out.append({
            "id": r[0],
            "name": r[1] or "",
            "avatar": r[2] or "",
            "seconds": int(r[3] or 0),
        })
    return web.json_response(out)


async def web_playlists(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram.", 401)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Неверная сессия.", 401)
    try:
        body = await request.json()
    except Exception:
        return _json_error("Некорректные данные.", 400)
    name = str(body.get("name") or "Плейлист").strip()[:50] or "Плейлист"
    user = _get_mp3ier_user(user_id) or _mp3ier_defaults()
    user["id"] = user_id
    user["name"] = str(session.get("first_name") or session.get("username") or user_id)
    user["username"] = str(session.get("username") or "")
    user["avatar"] = str(session.get("photo_url") or "")
    playlist = {"id": secrets.token_urlsafe(8), "name": name, "tracks": []}
    user["playlists"].append(playlist)
    _save_mp3ier_user(user_id, user["name"], user["username"], user["avatar"], user["seconds"], user["likes"], user["playlists"], user["history"])
    return web.json_response(playlist)


async def web_playlists_add(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram.", 401)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Неверная сессия.", 401)
    try:
        body = await request.json()
    except Exception:
        return _json_error("Некорректные данные.", 400)
    pid = body.get("playlist")
    track = body.get("track") or {}
    if not pid:
        return _json_error("Плейлист не указан.", 400)
    user = _get_mp3ier_user(user_id) or _mp3ier_defaults()
    user["id"] = user_id
    for p in user["playlists"]:
        if p.get("id") == pid:
            if not any(t.get("id") == track.get("id") for t in p["tracks"]):
                p["tracks"].append(track)
            _save_mp3ier_user(user_id, user["name"], user["username"], user["avatar"], user["seconds"], user["likes"], user["playlists"], user["history"])
            return web.json_response(p)
    return _json_error("Плейлист не найден.", 404)


async def web_playlist_cover_upload(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram.", 401)
    if Image is None:
        return _json_error("Загрузка обложек временно недоступна: на сервере не установлен Pillow.", 503)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Неверная сессия.", 401)
    if _rate_limited(request, "playlist-cover", 8):
        return _json_error("Слишком много загрузок. Попробуйте позже.", 429)

    reader = await request.multipart()
    playlist_id = ""
    payload = bytearray()
    found_file = False
    while True:
        part = await reader.next()
        if part is None:
            break
        if part.name == "playlist":
            playlist_id = (await part.text())[:80]
        elif part.name == "file":
            found_file = True
            declared = (part.headers.get("Content-Type") or "").lower().split(";", 1)[0].strip()
            if declared not in {"image/jpeg", "image/png", "image/webp"}:
                return _json_error("Разрешены только JPEG, PNG и WebP.", 415)
            while True:
                chunk = await part.read_chunk(size=64 * 1024)
                if not chunk:
                    break
                payload.extend(chunk)
                if len(payload) > PLAYLIST_COVER_MAX_BYTES:
                    return _json_error("Файл слишком большой. Максимум 8 МБ.", 413)
    if not found_file or not payload or not playlist_id:
        return _json_error("Выберите изображение и плейлист.", 400)

    user = _get_mp3ier_user(user_id) or _mp3ier_defaults()
    playlist = next((p for p in user.get("playlists", []) if str(p.get("id")) == playlist_id), None)
    if playlist is None:
        return _json_error("Плейлист не найден.", 404)

    def _sanitize_cover(raw: bytes) -> bytes:
        with Image.open(io.BytesIO(raw)) as source:
            if source.format not in {"JPEG", "PNG", "WEBP"}:
                raise ValueError("unsupported image format")
            if source.width < 64 or source.height < 64 or source.width * source.height > PLAYLIST_COVER_MAX_PIXELS:
                raise ValueError("invalid image dimensions")
            source.verify()
        with Image.open(io.BytesIO(raw)) as source:
            source.load()
            image = source.convert("RGB")
            image.thumbnail((1600, 1600), Image.Resampling.LANCZOS)
            out = io.BytesIO()
            image.save(out, format="WEBP", quality=88, method=5)
            return out.getvalue()

    try:
        clean_image = await asyncio.to_thread(_sanitize_cover, bytes(payload))
    except (UnidentifiedImageError, OSError, ValueError, Image.DecompressionBombError):
        return _json_error("Файл повреждён или не является изображением.", 415)

    PLAYLIST_COVER_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    user_dir = PLAYLIST_COVER_DIR / str(user_id)
    user_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    filename = secrets.token_hex(16) + ".webp"
    target = user_dir / filename
    try:
        target.write_bytes(clean_image)
        target.chmod(0o600)
    except OSError:
        return _json_error("Не удалось сохранить обложку.", 500)

    old_cover = str(playlist.get("cover") or "")
    playlist["cover"] = f"api/playlist-cover/{user_id}/{filename}"
    _save_mp3ier_user(user_id, user.get("name", ""), user.get("username", ""),
                      user.get("avatar", ""), user.get("seconds", 0),
                      user.get("likes", []), user.get("playlists", []),
                      user.get("history", []))
    if old_cover.startswith(f"api/playlist-cover/{user_id}/"):
        old_name = old_cover.rsplit("/", 1)[-1]
        if re.fullmatch(r"[a-f0-9]{32}\.webp", old_name):
            (user_dir / old_name).unlink(missing_ok=True)
    return web.json_response({"ok": True, "cover": playlist["cover"]})


async def web_playlist_cover(request: web.Request) -> web.Response:
    session = _session_user(request)
    if session is None:
        return web.Response(status=401, text="Unauthorized")
    try:
        user_id = int(session.get("id"))
        requested_user = int(request.match_info.get("user_id", ""))
    except (TypeError, ValueError):
        return web.Response(status=404, text="Not found")
    filename = request.match_info.get("filename", "")
    if requested_user != user_id or not re.fullmatch(r"[a-f0-9]{32}\.webp", filename):
        return web.Response(status=404, text="Not found")
    path = PLAYLIST_COVER_DIR / str(user_id) / filename
    if not path.is_file():
        return web.Response(status=404, text="Not found")
    return web.FileResponse(path, headers={
        "Content-Type": "image/webp",
        "Cache-Control": "private, max-age=86400",
        "X-Content-Type-Options": "nosniff",
    })


def _row_fallback_track(row: dict) -> dict | None:
    """Минимальный трек из строки БД, если метаданные провайдера недоступны."""
    key = str(row.get("track_id") or "")
    if not key:
        return None
    provider_name, native_id = _split_key(key)
    native = str(native_id or "")
    track = _base_track(provider_name, native)
    track.update({
        "title": _clean_text(row.get("title") or "?") or "?",
        "artist": _clean_text(row.get("artist") or "") or "—",
        "duration_ms": int(row.get("duration_ms") or 0),
        "playable": True,
    })
    return track


def _stream_cache_if_ready(row_id: int) -> Path | None:
    cache_path = STREAM_CACHE_DIR / f"{row_id}.mp3"
    try:
        if cache_path.is_file() and cache_path.stat().st_size > 1024:
            return cache_path
    except OSError:
        pass
    return None


def _stream_cache_any(row_id: int) -> tuple[Path, str] | None:
    """Любой готовый кэш стрима: mp3/m4a/webm -> (путь, расширение)."""
    for ext in ("mp3", "m4a", "webm"):
        cache_path = STREAM_CACHE_DIR / f"{row_id}.{ext}"
        try:
            if cache_path.is_file() and cache_path.stat().st_size > 1024:
                return cache_path, ext
        except OSError:
            continue
    return None


def _store_stream_cache(src: Path, row_id: int, ext: str = "mp3") -> None:
    """Атомарно сохраняет полный аудиофайл в кэш стримов."""
    try:
        if not src.is_file() or src.stat().st_size <= 1024:
            return
        ext = str(ext or "mp3").lstrip(".").lower()
        if ext not in ("mp3", "m4a", "webm"):
            ext = "mp3"
        STREAM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        target = STREAM_CACHE_DIR / f"{row_id}.{ext}"
        tmp_path = None
        try:
            with tempfile.NamedTemporaryFile(
                prefix=f"{row_id}.", suffix=".part",
                dir=STREAM_CACHE_DIR, delete=False,
            ) as tmp:
                tmp_path = Path(tmp.name)
                with src.open("rb") as fh:
                    shutil.copyfileobj(fh, tmp, 1024 * 1024)
            if tmp_path.stat().st_size > 1024:
                os.replace(tmp_path, target)
                tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
    except OSError as exc:
        log.info("stream cache store failed id=%s: %s", row_id, exc)


async def web_prepare(request: web.Request) -> web.Response:
    if _session_user(request) is None:
        return _json_error("Войдите через Telegram, чтобы слушать музыку.", 401)
    if _rate_limited(request, "prepare", 8):
        return _json_error("Слишком много скачиваний. Подождите минуту.", 429)
    if not PROVIDERS:
        return _json_error("Сервис ещё поднимается. Попробуйте через минуту.", 503)

    try:
        body = await request.json()
        row_id = int(body.get("id"))
    except Exception:
        return _json_error("Некорректный трек.", 400)

    row = track_row_by_id(row_id)
    if row is None:
        return _json_error("Трек не найден в базе.", 404)

    token = secrets.token_urlsafe(24)
    path = DOWNLOAD_DIR / f"{token}.mp3"
    prepared = False
    prepare_started = time.monotonic()
    try:
        cache_hit = _stream_cache_any(row_id)
        cache_src = cache_hit[0] if cache_hit else None
        cache_ext = cache_hit[1] if cache_hit else "mp3"
        track = await fetch_track_obj(row, fast=bool(cache_src))
        if track is None:
            track = _row_fallback_track(row) if cache_src is not None else None
        if track is None:
            return _json_error("Трек недоступен.", 404)
        if cache_src is not None:
            path = DOWNLOAD_DIR / f"{token}.{cache_ext}"
            copy_started = time.monotonic()
            await asyncio.to_thread(shutil.copyfile, cache_src, path)
            log.info(
                "Mini App: prepare reused stream cache id=%s bytes=%s copy=%.3fs",
                row_id, path.stat().st_size, time.monotonic() - copy_started,
            )
        else:
            actual = await download_track(track, path)
            if isinstance(actual, Path):
                path = actual
            ext = path.suffix.lstrip(".") or "mp3"
            await asyncio.to_thread(_store_stream_cache, path, row_id, ext)
        if not path.exists() or path.stat().st_size <= 1024:
            raise RuntimeError("пустой файл")
        tag_started = time.monotonic()
        await asyncio.to_thread(tag_audio, path, row, track)
        ext = path.suffix.lstrip(".") or "mp3"
        filename = _download_filename(row, track, ext)
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
        DOWNLOAD_META[token] = {
            "filename": filename,
            "title": _display_title(row, track),
            "artist": row.get("artist") or artists_of(track),
            "ext": ext,
            "ts": time.time(),
        }
        log.info(
            "Mini App: подготовлен %s (%s байт, cache=%s, total=%.2fs, tag=%.2fs)",
            filename, path.stat().st_size, bool(cache_src),
            time.monotonic() - prepare_started, time.monotonic() - tag_started,
        )
        prepared = True
        return web.json_response({
            "token": token,
            "url": f"api/file/{token}",
            "filename": filename,
            "expires_in": DOWNLOAD_TTL,
        })
    except asyncio.CancelledError:
        DOWNLOAD_META.pop(token, None)
        _secure_delete(path)
        raise
    except Exception:
        log.exception("web prepare failed (track id=%s)", row_id)
        DOWNLOAD_META.pop(token, None)
        return _json_error("Не удалось скачать трек. Попробуйте другой.", 502)
    finally:
        if not prepared:
            _secure_delete(path)


def _read_range(path: Path, offset: int, size: int) -> bytes:
    with path.open("rb") as fh:
        fh.seek(offset)
        return fh.read(size)


async def _stream_youtube_growing(request, track, row_id, cache_path):
    """Отдаёт YouTube-звук по мере скачивания (webm/m4a), кэшируя файл на диск."""
    key = str(track.get("track_id") or track.get("key") or "")
    video_id = _split_key(key)[1]
    if not video_id:
        raise RuntimeError("нет video id")
    m4a_path = STREAM_CACHE_DIR / f"{row_id}.m4a"
    webm_path = STREAM_CACHE_DIR / f"{row_id}.webm"
    STREAM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    tmpdir = Path(tempfile.mkdtemp(prefix=".ytgrow_", dir=str(STREAM_CACHE_DIR)))
    outtmpl = str(tmpdir / "a.%(ext)s")
    cmd = [
        YTDLP_BIN, "--no-warnings", "--no-playlist", "--force-overwrites",
        "--force-ipv4", "--concurrent-fragments", "8",
        "-f", "bestaudio[ext=webm]/bestaudio",
        "-o", outtmpl, f"https://www.youtube.com/watch?v={video_id}",
    ]
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL,
        start_new_session=True,
    )
    final_path: Path | None = None
    part: Path | None = None
    try:
        # Ждём первые байты, чтобы определить контейнер.
        for _ in range(200):
            files = list(tmpdir.glob("a.*"))
            if files and files[0].stat().st_size >= 4096:
                part = files[0]
                break
            if proc.returncode is not None:
                break
            await asyncio.sleep(0.2)
        if part is None:
            raise RuntimeError("yt-dlp не начал писать")
        head = await asyncio.to_thread(_read_range, part, 0, 16)
        is_mp4 = b"ftyp" in head
        ctype = "audio/mp4" if is_mp4 else "audio/webm"
        final_path = m4a_path if is_mp4 else webm_path
        log.info("Mini App: stream id=%s youtube (growing %s)", row_id, ctype)
        response = web.StreamResponse(status=200, headers={
            "Content-Type": ctype,
            "Cache-Control": "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        })
        await response.prepare(request)
        sent = 0
        idle = 0.0
        try:
            while True:
                size = part.stat().st_size if part.exists() else 0
                if size > sent:
                    data = await asyncio.to_thread(_read_range, part, sent, size - sent)
                    if data:
                        await response.write(data)
                        sent += len(data)
                    idle = 0.0
                if proc.returncode is not None:
                    size = part.stat().st_size if part.exists() else 0
                    if size > sent:
                        data = await asyncio.to_thread(_read_range, part, sent, size - sent)
                        if data:
                            await response.write(data)
                    break
                await asyncio.sleep(0.2)
                idle += 0.2
                if idle > 45:
                    raise RuntimeError("поток завис")
            await response.write_eof()
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("youtube growing write failed (id=%s)", row_id)
        return response
    finally:
        if proc.returncode is None:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except Exception:
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
            try:
                await asyncio.wait_for(proc.wait(), timeout=3)
            except Exception:
                pass
        try:
            if final_path is not None and proc.returncode == 0:
                files = [f for f in tmpdir.glob("a.*") if not f.name.endswith(".part")]
                if not files:
                    files = list(tmpdir.glob("a.*"))
                src = files[0] if files else None
                if src is not None and src.exists() and src.stat().st_size > 1024:
                    os.replace(src, final_path)
        except OSError:
            pass
        shutil.rmtree(tmpdir, ignore_errors=True)


def _next_stream_chunk(iterator):
    """Читает очередной блок requests-потока; вызывается через to_thread."""
    try:
        return next(iterator)
    except StopIteration:
        return None


async def _proxy_stream_response(
    request, upstream, *, row_id: int, cache_target: Path | None,
    full_request: bool, ctype_fallback: str = "audio/mpeg",
):
    """Проксирует открытый аудио-поток (Range) и при full-запросе кэширует файл."""
    temp_path: Path | None = None
    temp_file = None
    try:
        ctype = (upstream.headers.get("Content-Type") or "").lower()
        if "audio" not in ctype and "video/mp4" not in ctype:
            ctype = ctype_fallback
        if "webm" in ctype:
            ctype = "audio/webm"
        elif "mp4" in ctype or "m4a" in ctype:
            ctype = "audio/mp4"
        content_range = upstream.headers.get("Content-Range") or ""
        complete_range = False
        range_total: int | None = None
        if content_range:
            match = re.match(r"bytes\s+(\d+)-(\d+)/(\d+)", content_range.strip())
            if match:
                r_start, r_end, r_total = (
                    int(match.group(1)), int(match.group(2)), int(match.group(3)),
                )
                if r_start == 0 and r_total > 0 and r_end == r_total - 1:
                    complete_range = True
                    range_total = r_total
        cacheable = bool(
            cache_target is not None and full_request and (
                (upstream.status_code == 200 and not content_range)
                or (upstream.status_code == 206 and complete_range)
            )
        )
        upstream_length = upstream.headers.get("Content-Length")
        try:
            expected_length = int(upstream_length) if upstream_length else None
        except (TypeError, ValueError):
            expected_length = None
        if complete_range:
            expected_length = range_total
        headers = {
            "Content-Type": ctype,
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=86400" if cacheable else "private, max-age=3600",
            "X-Content-Type-Options": "nosniff",
        }
        for name in ("Content-Length", "Content-Range"):
            value = upstream.headers.get(name)
            if value:
                headers[name] = value

        if cacheable and cache_target is not None and not cache_target.exists():
            try:
                STREAM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                temp_file = tempfile.NamedTemporaryFile(
                    prefix=f"{row_id}.", suffix=".part",
                    dir=STREAM_CACHE_DIR, delete=False,
                )
                temp_path = Path(temp_file.name)
            except OSError:
                temp_file = None
                temp_path = None

        response = web.StreamResponse(status=upstream.status_code, headers=headers)
        try:
            await response.prepare(request)
            chunk_iterator = iter(upstream.iter_content(256 * 1024))
            while True:
                chunk = await asyncio.to_thread(_next_stream_chunk, chunk_iterator)
                if chunk is None:
                    break
                if not chunk:
                    continue
                if temp_file is not None:
                    temp_file.write(chunk)
                await response.write(chunk)
            await response.write_eof()
            if temp_file is not None:
                temp_file.close()
                temp_file = None
                if temp_path is not None and temp_path.stat().st_size > 1024:
                    actual_length = temp_path.stat().st_size
                    if expected_length is None or actual_length == expected_length:
                        if cache_target is not None:
                            os.replace(temp_path, cache_target)
                        temp_path = None
                    else:
                        log.warning(
                            "Mini App: incomplete stream cache id=%s expected=%s actual=%s",
                            row_id, expected_length, actual_length,
                        )
        except (ConnectionResetError, BrokenPipeError):
            pass
        finally:
            upstream.close()
            if temp_file is not None:
                temp_file.close()
            if temp_path is not None:
                _secure_delete(temp_path)
        return response
    finally:
        try:
            upstream.close()
        except Exception:
            pass


async def web_stream(request: web.Request) -> web.StreamResponse:
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram, чтобы слушать музыку.", 401)
    try:
        row_id = int(request.match_info.get("id", ""))
    except (TypeError, ValueError):
        return web.Response(status=404, text="Not found")
    row = track_row_by_id(row_id)
    if row is None:
        return web.Response(status=404, text="Not found")

    cache_path = STREAM_CACHE_DIR / f"{row_id}.mp3"
    cached = _stream_cache_if_ready(row_id)
    if cached is not None:
        return web.FileResponse(cached, headers={
            "Content-Type": "audio/mpeg",
            "Accept-Ranges": "bytes",
            "Cache-Control": "private, max-age=86400",
            "X-Content-Type-Options": "nosniff",
        })

    range_header = request.headers.get("Range") or ""
    full_request = not range_header or range_header.strip() == "bytes=0-"
    build_lock: asyncio.Lock | None = None
    lock_acquired = False
    if full_request:
        build_lock = _STREAM_BUILD_LOCKS.get(row_id)
        if build_lock is None:
            build_lock = asyncio.Lock()
            _STREAM_BUILD_LOCKS[row_id] = build_lock
        await build_lock.acquire()
        lock_acquired = True
        cached = _stream_cache_if_ready(row_id)
        if cached is not None:
            build_lock.release()
            lock_acquired = False
            return web.FileResponse(cached, headers={
                "Content-Type": "audio/mpeg",
                "Accept-Ranges": "bytes",
                "Cache-Control": "private, max-age=86400",
                "X-Content-Type-Options": "nosniff",
            })

    try:
        provider_name, _ = _split_key(str(row.get("track_id") or ""))
        track = await fetch_track_obj(row, fast=(provider_name == "yandex"))
        if track is None:
            return web.Response(status=404, text="Not found")
        provider = str(track.get("provider") or provider_name)
        client = PROVIDERS.get(provider)
        url = str(track.get("download_url") or track.get("stream_url") or "")
        if provider == "youtube":
            # YouTube: играем готовое аудио (m4a/webm) через Invidious-прокси,
            # без yt-dlp/ffmpeg в критическом пути воспроизведения.
            m4a_path = STREAM_CACHE_DIR / f"{row_id}.m4a"
            webm_path = STREAM_CACHE_DIR / f"{row_id}.webm"
            for cached_path, cached_type in ((m4a_path, "audio/mp4"), (webm_path, "audio/webm")):
                try:
                    if cached_path.is_file() and cached_path.stat().st_size > 1024:
                        if full_request:
                            try:
                                await asyncio.to_thread(
                                    _record_listen, int(session.get("id")), track,
                                )
                            except (TypeError, ValueError):
                                pass
                        return web.FileResponse(cached_path, headers={
                            "Content-Type": cached_type,
                            "Accept-Ranges": "bytes",
                            "Cache-Control": "private, max-age=86400",
                            "X-Content-Type-Options": "nosniff",
                        })
                except OSError:
                    pass
            video_id = (
                _youtube_video_id(track.get("id"))
                or _youtube_video_id(
                    _split_key(str(row.get("track_id") or track.get("key") or ""))[1]
                )
                or _youtube_video_id(str(track.get("download_url") or ""))
            )
            if not video_id:
                return web.Response(status=404, text="Not found")
            invidious = _get_invidious_client()
            open_audio = getattr(invidious, "open_audio", None)
            if not callable(open_audio):
                return web.Response(status=404, text="Not found")
            upstream_range = None if full_request else range_header
            try:
                upstream = await asyncio.to_thread(open_audio, video_id, upstream_range)
            except Exception:
                log.exception("youtube invidious stream failed (id=%s)", row_id)
                return web.Response(status=404, text="Not found")
            if full_request:
                try:
                    await asyncio.to_thread(
                        _record_listen, int(session.get("id")), track,
                    )
                except (TypeError, ValueError):
                    pass
            upstream_ctype = (upstream.headers.get("Content-Type") or "").lower()
            if "webm" in upstream_ctype:
                cache_target, ctype_fallback = webm_path, "audio/webm"
            else:
                cache_target, ctype_fallback = m4a_path, "audio/mp4"
            log.info(
                "Mini App: stream id=%s provider=youtube invidious (full=%s ctype=%s)",
                row_id, int(full_request), ctype_fallback,
            )
            return await _proxy_stream_response(
                request, upstream, row_id=row_id, cache_target=cache_target,
                full_request=full_request, ctype_fallback=ctype_fallback,
            )
        resolve = getattr(client, "resolve_stream", None)
        if provider in {"yandex", "vk"} and resolve is not None:
            try:
                url = await asyncio.to_thread(resolve, track) or url
            except Exception as exc:
                log.info("Mini App: stream resolve failed id=%s: %s", row_id, exc)
        elif not url.startswith("https://") and resolve is not None:
            try:
                url = await asyncio.to_thread(resolve, track) or ""
            except Exception:
                url = ""
        if not url.startswith("https://"):
            return web.Response(status=404, text="Not found")
        if full_request:
            try:
                await asyncio.to_thread(
                    _record_listen, int(session.get("id")), track,
                )
            except (TypeError, ValueError):
                pass
        client = PROVIDERS.get(provider)
        open_audio = getattr(client, "open_audio", None)
        if open_audio is None:
            log.info("Mini App: stream id=%s provider=%s (redirect)", row_id, provider)
            return web.HTTPFound(url, headers={"Cache-Control": "no-store"})
        # Для полного запроса не передаём Range наверх: тогда провайдер
        # отдаёт 200 и поток можно целиком сохранить в кэш.
        upstream_range = None if full_request else range_header
        try:
            upstream = await asyncio.to_thread(open_audio, url, upstream_range)
        except Exception:
            if provider not in {"yandex", "vk"} or resolve is None:
                raise
            invalidate = getattr(client, "invalidate_stream_url", None)
            if callable(invalidate):
                try:
                    invalidate(str(track.get("id") or ""))
                except Exception:
                    pass
            fresh_url = await asyncio.to_thread(resolve, track)
            if not fresh_url or fresh_url == url:
                raise
            url = fresh_url
            upstream = await asyncio.to_thread(open_audio, url, upstream_range)
        log.info("Mini App: stream id=%s provider=%s (proxy full=%s)", row_id, provider, int(full_request))
        return await _proxy_stream_response(
            request, upstream, row_id=row_id, cache_target=cache_path,
            full_request=full_request, ctype_fallback="audio/mpeg",
        )
    except asyncio.CancelledError:
        raise
    except Exception:
        log.exception("web stream failed (track id=%s)", row_id)
        return web.Response(status=404, text="Not found")
    finally:
        if lock_acquired and build_lock is not None:
            build_lock.release()


def _parse_range(header: str, size: int) -> tuple[int, int] | None:
    if not header or not header.startswith("bytes="):
        return None
    spec = header[6:].split(",", 1)[0].strip()
    if "-" not in spec:
        return None
    left, right = spec.split("-", 1)
    try:
        if left == "":
            suffix = int(right)
            if suffix <= 0:
                return None
            start = max(0, size - suffix)
            end = size - 1
        else:
            start = int(left)
            end = int(right) if right else size - 1
    except ValueError:
        return None
    if start < 0 or start >= size or start > end:
        return None
    return start, min(end, size - 1)


def _public_file_url(request: web.Request, token: str) -> str:
    if WEBAPP_URL:
        return WEBAPP_URL.rstrip("/") + f"/api/pub/{token}"
    scheme = request.headers.get("X-Forwarded-Proto") or request.scheme
    host = request.headers.get("X-Forwarded-Host") or request.host
    prefix = (request.headers.get("X-Forwarded-Prefix") or "").rstrip("/")
    if not prefix:
        original = (
            request.headers.get("X-Original-URI")
            or request.headers.get("X-Forwarded-Uri")
            or ""
        )
        if "/api/" in original:
            prefix = original.split("/api/", 1)[0].rstrip("/")
        elif original.startswith("/"):
            prefix = original.rstrip("/")
    return f"{scheme}://{host}{prefix}/api/pub/{token}"


async def web_share(request: web.Request) -> web.Response:
    """Готовит трек и отдаёт его в Telegram:
    WebApp.shareMessage (savePreparedInlineMessage) либо сообщением от бота."""
    session = _session_user(request)
    if session is None:
        return _json_error("Войдите через Telegram.", 401)
    if _rate_limited(request, "share", 6):
        return _json_error("Слишком часто. Подождите минуту.", 429)
    if not PROVIDERS:
        return _json_error("Сервис ещё поднимается. Попробуйте через минуту.", 503)
    try:
        body = await request.json()
        row_id = int(body.get("id"))
        direct_send = bool(body.get("direct"))
    except Exception:
        return _json_error("Некорректный трек.", 400)
    try:
        user_id = int(session.get("id"))
    except (TypeError, ValueError):
        return _json_error("Неверная сессия.", 401)
    row = track_row_by_id(row_id)
    if row is None:
        return _json_error("Трек не найден.", 404)
    cache_hit = _stream_cache_any(row_id)
    cache_src = cache_hit[0] if cache_hit else None
    cache_ext = cache_hit[1] if cache_hit else "mp3"
    track = await fetch_track_obj(row, fast=bool(cache_src))
    if track is None:
        track = _row_fallback_track(row) if cache_src is not None else None
    if track is None:
        return _json_error("Трек недоступен.", 404)

    token = secrets.token_urlsafe(24)
    path = DOWNLOAD_DIR / f"{token}.mp3"
    try:
        if cache_src is not None:
            path = DOWNLOAD_DIR / f"{token}.{cache_ext}"
            await asyncio.to_thread(shutil.copyfile, cache_src, path)
            log.info("Mini App: share reused stream cache id=%s", row_id)
        else:
            actual = await download_track(track, path)
            if isinstance(actual, Path):
                path = actual
            ext = path.suffix.lstrip(".") or "mp3"
            await asyncio.to_thread(_store_stream_cache, path, row_id, ext)
        if not path.exists() or path.stat().st_size <= 1024:
            raise RuntimeError("пустой файл")
        await asyncio.to_thread(tag_audio, path, row, track)
        ext = path.suffix.lstrip(".") or "mp3"
        filename = _download_filename(row, track, ext)
        title = _display_title(row, track)
        artist = row.get("artist") or artists_of(track)
        duration = int((row.get("duration_ms") or track.get("duration_ms") or 0) // 1000)
        DOWNLOAD_META[token] = {
            "filename": filename, "title": title, "artist": artist,
            "ext": ext, "ts": time.time(),
            "expires": time.time() + max(DOWNLOAD_TTL, SHARE_TTL),
        }
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass

        bot = _BOT
        # 1) Нативный шаринг через Telegram WebApp.shareMessage.
        if bot is not None and not direct_send:
            pub_url = _public_file_url(request, token)
            if pub_url:
                try:
                    from aiogram.types import InlineQueryResultAudio
                    thumb_url = inline_thumbnail_url(track)
                    result_kwargs = {
                        "id": token[:64],
                        "audio_url": pub_url,
                        "title": (title or "?")[:64],
                        "performer": (artist or "?")[:64],
                        "audio_duration": duration or None,
                    }
                    if thumb_url:
                        result_kwargs["thumbnail_url"] = thumb_url
                    prepared = await bot.save_prepared_inline_message(
                        user_id=user_id,
                        result=InlineQueryResultAudio(**result_kwargs),
                        allow_user_chats=True,
                        allow_bot_chats=True,
                        allow_group_chats=True,
                        allow_channel_chats=True,
                    )
                    return web.json_response({"mode": "share", "share_id": prepared.id})
                except Exception as e:
                    log.warning("shareMessage подготовка не удалась: %s", e)

        # 2) Фолбэк — бот отправляет аудио как обычное сообщение в чат.
        if bot is not None:
            try:
                thumb_path = DOWNLOAD_DIR / f"{token}.jpg"
                thumb = await get_thumbnail(track, thumb_path)
                msg = await bot.send_audio(
                    chat_id=user_id,
                    audio=FSInputFile(path, filename=filename),
                    thumbnail=FSInputFile(thumb) if thumb else None,
                    title=title or "?",
                    performer=artist or "?",
                    duration=duration or 0,
                    caption=audio_caption(
                        title or "?", artist or "?",
                        human_duration(row.get("duration_ms") or 0), row["id"],
                    ),
                )
                if msg and msg.audio and msg.audio.file_id:
                    set_file_id(row["id"], msg.audio.file_id)
                return web.json_response({"mode": "message"})
            except Exception as e:
                log.warning("share send_audio не удалось: %s", e)

        # 3) Последний резерв — прямая ссылка на скачивание.
        return web.json_response({
            "mode": "download", "url": f"api/file/{token}", "filename": filename,
        })
    except asyncio.CancelledError:
        DOWNLOAD_META.pop(token, None)
        _secure_delete(path)
        raise
    except Exception:
        log.exception("web share failed (track id=%s)", row_id)
        DOWNLOAD_META.pop(token, None)
        _secure_delete(path)
        return _json_error("Не удалось подготовить трек. Попробуйте другой.", 502)


def _download_file_path(token: str) -> Path | None:
    meta = DOWNLOAD_META.get(token) or {}
    ext = str(meta.get("ext") or "").lstrip(".").lower()
    candidates = [ext] if ext in ("mp3", "m4a", "webm") else []
    candidates = list(dict.fromkeys([*candidates, "mp3", "m4a", "webm"]))
    for item in candidates:
        path = DOWNLOAD_DIR / f"{token}.{item}"
        try:
            if path.is_file():
                return path
        except OSError:
            continue
    return None


async def web_pub_file(request: web.Request) -> web.StreamResponse:
    """Публичная выдача подготовленного файла для Telegram (по токену, без удаления)."""
    token = request.match_info.get("token", "")
    if not _TOKEN_RE.fullmatch(token):
        return web.Response(status=404, text="Not found")
    path = _download_file_path(token)
    if path is None:
        return web.Response(status=404, text="Not found")
    size = path.stat().st_size
    meta = DOWNLOAD_META.get(token) or {}
    default_name = f"track{path.suffix}"
    filename = meta.get("filename") or default_name
    ascii_name = _ascii_filename(filename)
    start, end, status = 0, size - 1, 200
    range_header = request.headers.get("Range")
    if range_header:
        parsed = _parse_range(range_header, size)
        if parsed is None:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        start, end = parsed
        status = 206
    headers = {
        "Content-Type": _download_content_type(path),
        "Content-Disposition": f"inline; filename=\"{ascii_name}\"",
        "Content-Length": str(end - start + 1),
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, max-age=300",
        "X-Content-Type-Options": "nosniff",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    DOWNLOADS_IN_FLIGHT.add(token)
    response = web.StreamResponse(status=status, headers=headers)
    try:
        await response.prepare(request)
        with path.open("rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(256 * 1024, left))
                if not chunk:
                    break
                await response.write(chunk)
                left -= len(chunk)
        await response.write_eof()
    except asyncio.CancelledError:
        raise
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        DOWNLOADS_IN_FLIGHT.discard(token)
    return response


async def web_file(request: web.Request) -> web.StreamResponse:
    token = request.match_info.get("token", "")
    if not _TOKEN_RE.fullmatch(token):
        return web.Response(status=404, text="Файл удалён")
    path = _download_file_path(token)
    if path is None:
        return web.Response(status=404, text="Файл удалён")
    if token in DOWNLOADS_IN_FLIGHT:
        return web.Response(status=409, text="Файл уже загружается")

    size = path.stat().st_size
    meta = DOWNLOAD_META.get(token) or {}
    default_name = f"track{path.suffix}"
    filename = meta.get("filename") or default_name
    ascii_name = _ascii_filename(filename)

    start, end, status = 0, size - 1, 200
    range_header = request.headers.get("Range")
    if range_header:
        parsed = _parse_range(range_header, size)
        if parsed is None:
            return web.Response(status=416, headers={"Content-Range": f"bytes */{size}"})
        start, end = parsed
        status = 206

    headers = {
        "Content-Type": _download_content_type(path),
        "Content-Disposition": f"attachment; filename=\"{ascii_name}\"; filename*=UTF-8''{quote(filename)}",
        "Content-Length": str(end - start + 1),
        "Accept-Ranges": "bytes",
        "Cache-Control": "private, no-store, max-age=0, must-revalidate",
        "X-Content-Type-Options": "nosniff",
    }
    if status == 206:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    DOWNLOADS_IN_FLIGHT.add(token)
    response = web.StreamResponse(status=status, headers=headers)
    try:
        await response.prepare(request)
        with path.open("rb") as fh:
            fh.seek(start)
            left = end - start + 1
            while left > 0:
                chunk = fh.read(min(256 * 1024, left))
                if not chunk:
                    break
                await response.write(chunk)
                left -= len(chunk)
        await response.write_eof()
    except asyncio.CancelledError:
        raise
    except (ConnectionResetError, BrokenPipeError):
        pass
    finally:
        DOWNLOADS_IN_FLIGHT.discard(token)
        DOWNLOAD_META.pop(token, None)
        _secure_delete(path)
    return response


async def web_file_status(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "")
    if not _TOKEN_RE.fullmatch(token):
        return web.json_response({"exists": False}, status=404)
    return web.json_response({"exists": _download_file_path(token) is not None})


async def web_file_cancel(request: web.Request) -> web.Response:
    token = request.match_info.get("token", "")
    if not _TOKEN_RE.fullmatch(token) or token in DOWNLOADS_IN_FLIGHT:
        return _json_error("Файл уже удалён или загружается.", 409)
    path = _download_file_path(token)
    if path is not None:
        _secure_delete(path)
    DOWNLOAD_META.pop(token, None)
    return web.json_response({"ok": True})


async def _security_headers(request: web.Request, response: web.StreamResponse) -> None:
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")
    response.headers.setdefault("X-Robots-Tag", "noindex, nofollow, noarchive")


async def web_index(request: web.Request) -> web.StreamResponse:
    return web.FileResponse(
        WEBAPP_DIR / "index.html",
        headers={
            "Cache-Control": "no-cache, no-store, must-revalidate",
            "X-Robots-Tag": "noindex, nofollow, noarchive",
        },
    )


_ASSET_CONTENT_TYPES = {
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".json": "application/json; charset=utf-8",
    ".webmanifest": "application/manifest+json; charset=utf-8",
    ".svg": "image/svg+xml",
    ".webp": "image/webp",
    ".png": "image/png",
    ".jpg": "image/jpeg",
    ".jpeg": "image/jpeg",
    ".gif": "image/gif",
    ".ico": "image/x-icon",
    ".ttf": "font/ttf",
}


def _static_asset_response(request: web.Request, path: Path) -> web.StreamResponse:
    headers = {
        "Cache-Control": "public, max-age=86400",
        "X-Robots-Tag": "noindex, nofollow, noarchive",
    }
    content_type = _ASSET_CONTENT_TYPES.get(path.suffix.lower())
    if content_type:
        headers["Content-Type"] = content_type
    gz_path = path.with_name(path.name + ".gz")
    accepts_gzip = "gzip" in request.headers.get("Accept-Encoding", "").lower()
    if accepts_gzip and gz_path.is_file():
        try:
            if gz_path.stat().st_mtime >= path.stat().st_mtime:
                headers["Content-Encoding"] = "gzip"
                headers["Vary"] = "Accept-Encoding"
                return web.FileResponse(gz_path, headers=headers)
        except OSError:
            pass
    return web.FileResponse(path, headers=headers)


def _asset_handler(name: str):
    async def handler(request: web.Request) -> web.StreamResponse:
        path = WEBAPP_DIR / name
        if not path.is_file():
            return web.Response(status=404, text="Not found")
        return _static_asset_response(request, path)
    return handler


_FONT_FILES = {
    "roboto-flex-cyrillic-ext.woff2",
    "roboto-flex-cyrillic.woff2",
    "roboto-flex-latin-ext.woff2",
    "roboto-flex-latin.woff2",
}


async def web_asset(request: web.Request) -> web.StreamResponse:
    name = request.match_info.get("name", "")
    if not name or "/" in name or "\\" in name:
        return web.Response(status=404, text="Not found")
    path = WEBAPP_DIR / "assets" / name
    if not path.is_file():
        return web.Response(status=404, text="Not found")
    return _static_asset_response(request, path)


def _web_subdir_asset(subdir: str):
    async def handler(request: web.Request) -> web.StreamResponse:
        name = request.match_info.get("name", "")
        if not name or "/" in name or "\\" in name or ".." in name:
            return web.Response(status=404, text="Not found")
        path = WEBAPP_DIR / subdir / name
        if not path.is_file():
            return web.Response(status=404, text="Not found")
        return _static_asset_response(request, path)
    return handler


async def web_font(request: web.Request) -> web.StreamResponse:
    name = request.match_info.get("name", "")
    if name not in _FONT_FILES:
        return web.Response(status=404, text="Not found")
    return web.FileResponse(
        WEBAPP_DIR / "fonts" / name,
        headers={
            "Content-Type": "font/woff2",
            "Cache-Control": "public, max-age=86400",
            "X-Robots-Tag": "noindex, nofollow, noarchive",
        },
    )


def create_web_app() -> web.Application:
    app = web.Application(client_max_size=PLAYLIST_COVER_MAX_BYTES + 256 * 1024)
    app.on_response_prepare.append(_security_headers)
    app.router.add_get("/", web_index)
    app.router.add_get("/index.html", web_index)
    app.router.add_get("/app.css", _asset_handler("app.css"))
    app.router.add_get("/app.js", _asset_handler("app.js"))
    app.router.add_get("/style.css", _asset_handler("style.css"))
    app.router.add_get("/theme.css", _asset_handler("theme.css"))
    app.router.add_get("/liquid-design.css", _asset_handler("liquid-design.css"))
    app.router.add_get("/theme.js", _asset_handler("theme.js"))
    app.router.add_get("/boot-loader.js", _asset_handler("boot-loader.js"))
    app.router.add_get("/manifest.webmanifest", _asset_handler("manifest.webmanifest"))
    app.router.add_get("/pwa-login.css", _asset_handler("pwa-login.css"))
    app.router.add_get("/assets/{name}", web_asset)
    app.router.add_get("/ducks/{name}", _web_subdir_asset("ducks"))
    app.router.add_get("/lottie/{name}", _web_subdir_asset("lottie"))
    app.router.add_get("/icons/{name}", _web_subdir_asset("icons"))
    app.router.add_get("/favicon.svg", _asset_handler("favicon.svg"))
    app.router.add_get("/fonts/{name}", web_font)
    app.router.add_get("/api/config", web_config)
    app.router.add_get("/api/me", web_me)
    app.router.add_get("/api/trending", web_trending)
    app.router.add_post("/api/like", web_like)
    app.router.add_post("/api/listen", web_listen)
    app.router.add_get("/api/leaderboard", web_leaderboard)
    app.router.add_post("/api/playlists", web_playlists)
    app.router.add_post("/api/playlists/add", web_playlists_add)
    app.router.add_post("/api/playlists/cover", web_playlist_cover_upload)
    app.router.add_get("/api/playlist-cover/{user_id}/{filename}", web_playlist_cover)
    app.router.add_get("/api/profile/avatar", web_profile_avatar)
    app.router.add_get("/api/auth/session", web_auth_session)
    app.router.add_post("/api/auth/webapp", web_auth_webapp)
    app.router.add_post("/api/auth/logout", web_auth_logout)
    app.router.add_post("/api/auth/start", web_auth_start)
    app.router.add_get("/api/auth/poll", web_auth_poll)
    app.router.add_get("/api/search", web_search)
    app.router.add_get("/api/suggest", web_suggest)
    app.router.add_get("/api/wave", web_wave)
    app.router.add_get("/api/lyrics", web_lyrics)
    app.router.add_post("/api/prepare", web_prepare)
    app.router.add_get("/api/stream/{id}", web_stream)
    app.router.add_get("/api/file/{token}", web_file, allow_head=False)
    app.router.add_post("/api/share", web_share)
    app.router.add_get("/api/pub/{token}", web_pub_file, allow_head=True)
    app.router.add_get("/api/file/{token}/status", web_file_status)
    app.router.add_delete("/api/file/{token}", web_file_cancel)
    app.router.add_get("/healthz", lambda request: web.json_response({"ok": True}))
    app.router.add_get("/api/yt/health", web_yt_health)
    return app


async def start_webapp() -> web.AppRunner:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    for stale in DOWNLOAD_DIR.iterdir():
        if stale.is_file():
            _secure_delete(stale)
    DOWNLOAD_META.clear()
    STREAM_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    runner = web.AppRunner(create_web_app(), access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, WEBAPP_HOST, WEBAPP_PORT)
    await site.start()
    log.info("Mini App: http://%s:%s/ (публичный URL: %s)", WEBAPP_HOST, WEBAPP_PORT, WEBAPP_URL or "не задан")
    return runner


async def temp_cleanup_loop() -> None:
    while True:
        try:
            now = time.time()
            if DOWNLOAD_DIR.exists():
                for path in DOWNLOAD_DIR.iterdir():
                    if not path.is_file() or path.stem in DOWNLOADS_IN_FLIGHT:
                        continue
                    try:
                        mtime = path.stat().st_mtime
                    except FileNotFoundError:
                        continue
                    meta = DOWNLOAD_META.get(path.stem) or {}
                    expires = meta.get("expires")
                    expired = (now > float(expires)) if expires else (now - mtime > DOWNLOAD_TTL)
                    if expired:
                        _secure_delete(path)
                        DOWNLOAD_META.pop(path.stem, None)
            if STREAM_CACHE_DIR.exists():
                for path in STREAM_CACHE_DIR.iterdir():
                    if not path.is_file():
                        continue
                    try:
                        mtime = path.stat().st_mtime
                    except FileNotFoundError:
                        continue
                    if now - mtime > STREAM_CACHE_TTL:
                        _secure_delete(path)
            monotonic_now = time.monotonic()
            for key, hits in list(_RATE.items()):
                while hits and monotonic_now - hits[0] >= 120:
                    hits.popleft()
                if not hits:
                    _RATE.pop(key, None)
        except Exception:
            log.exception("download cleanup failed")
        await asyncio.sleep(30)


def webapp_kb() -> InlineKeyboardMarkup | None:
    if not WEBAPP_URL:
        return None
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text="Открыть приложение", web_app=WebAppInfo(url=WEBAPP_URL))
    ]])


# ====================== ХЭНДЛЕРЫ ======================

dp = Dispatcher()


@dp.message(CommandStart())
async def cmd_start(msg: Message, command: CommandObject | None = None) -> None:
    if not is_allowed(msg.from_user.id):
        return await msg.answer(f"{E('cross')} Нет доступа.")

    arg = (command.args if command else "") or ""

    if arg.startswith("login_"):
        code = arg[6:].strip()
        _cleanup_login_codes()
        entry = WEB_LOGIN_CODES.get(code)
        if not entry:
            return await msg.answer("Ссылка для входа устарела. Вернись на сайт MP3ier и попробуй снова.")
        user = _normalize_tg_user({
            "id": msg.from_user.id,
            "first_name": msg.from_user.first_name or "",
            "last_name": msg.from_user.last_name or "",
            "username": msg.from_user.username or "",
            "auth_date": int(time.time()),
        })
        if not user:
            return await msg.answer("Не удалось подтвердить вход. Попробуй ещё раз.")
        entry["user"] = user
        entry["confirmed"] = int(time.time())
        return await msg.answer("✅ Вход подтверждён. Вернись на сайт MP3ier — он откроется автоматически.")

    # «✨ Чаще всего ищут» из инлайна: топ-5 как кнопки (как выдача поиска).
    if arg == "top":
        top = top_tracks(5)
        if not top:
            return await msg.answer(
                f"{E('search')} <b>Чаще всего ищут</b>\n\n"
                "Пока никто ничего не искал — стань первым! Отправь название трека."
            )
        keys = [r["track_id"] for r in top if r.get("track_id")]
        try:
            fetched = await asyncio.to_thread(_tracks_by_ids_sync, keys, top)
        except Exception:
            fetched = None
        tracks = (fetched or [])[:5]
        if not tracks:
            return await msg.answer(f"{E('cross')} <b>Топ пока недоступен.</b> Попробуй позже.")
        cleanup_cache()
        token = secrets.token_urlsafe(6)
        SEARCHES[token] = {"tracks": tracks, "user_id": msg.from_user.id, "ts": time.time()}
        await msg.answer(
            info_text("Чаще всего ищут", "Нажми на трек — пришлю MP3:"),
            reply_markup=results_kb(token, tracks),
        )
        return

    if arg == "miss":
        return await msg.answer(
            f"{E('search')} <b>По такому запросу ничего нет.</b>\n\n"
            "🤕 Такое даже Бетховен бы не сочинил..\n\n"
            "Проверь опечатки или попробуй другой запрос."
        )

    if arg == "ok":
        await msg.answer(
            info_text(
                "Поиск музыки — VK, Dydki, Audius, JioSaavn, Kuwo и другие",
                f"{E('note2')} Отправь <b>название</b> или <b>исполнителя</b> — найду треки.\n"
                f"{E('file')} Выбери нужный — пришлю MP3-файлом с обложкой.\n"
                f"{E('search')} В любом чате: <code>@{BOT_USERNAME} запрос</code> — инлайн-поиск.\n"
                "<i>Только полные треки: без 30-секундных превью.</i>",
            )
        )
        return

    # Диплинк «Найти трек по названию»: /start t{ID} — прислать аудио этого трека.
    if arg.startswith("t") and arg[1:].isdigit():
        row = track_row_by_deep_id(arg)
        if row is None:
            return await msg.answer(f"{E('cross')} Трек не найден в базе.")
        status = await msg.answer(f"{E('load')} <i>Ищу и качаю трек…</i>")
        asyncio.get_running_loop().run_in_executor(None, bump_hit, row["id"])
        try:
            ok = await send_track_audio(msg.bot, msg.chat.id, row, reply_to=status.message_id - 1)
        except Exception:
            log.exception("deep-link send failed")
            ok = False
        if ok:
            try:
                await status.delete()
            except Exception:
                pass
        else:
            await status.edit_text(f"{E('cross')} <b>Не получилось скачать трек</b>")
        return

    start_caption = info_text(
        f"<a href=\"https://telegram.me/{BOT_USERNAME}\">MP3ier</a> — удобный поиск музыки",
        f"{E('note2')} Отправь мне <b>название трека</b> или <b>имя артиста</b> и я найду его для тебя!\n\n"
        f"{E('search')} Я поддерживаю inline-режим: <code>@{BOT_USERNAME} запрос</code> — инлайн-поиск.",
    )
    app_kb = webapp_kb()
    gif_path = Path(__file__).parent / "assets" / "hello.mp4"
    if gif_path.exists() and gif_path.stat().st_size > 0:
        try:
            await msg.answer_animation(
                animation=FSInputFile(gif_path, filename="hello.mp4"),
                caption=start_caption,
                reply_markup=app_kb,
            )
            return
        except Exception as e:
            log.warning("hello.mp4 не отправился (%s) — текстом", e)
    await msg.answer(start_caption, reply_markup=app_kb)


@dp.message(Command("help"))
async def cmd_help(msg: Message) -> None:
    if not is_allowed(msg.from_user.id):
        return
    await msg.answer(
        f"{E('search')} <b>Что умеет этот бот?</b>\n\n<i><b>Поиск музыки:</b></i>\n<i>Отправь имя артиста или название композиции и бот найдет для тебя музыку.</i>",
        reply_markup=webapp_kb(),
    )


@dp.message(Command("app"))
async def cmd_app(msg: Message) -> None:
    if not is_allowed(msg.from_user.id):
        return
    kb = webapp_kb()
    if kb is None:
        return await msg.answer(f"{E('cross')} Приложение пока не настроено.")
    await msg.answer(f"{E('note')} <b>Поиск музыки</b>", reply_markup=kb)


@dp.inline_query()
async def on_inline(q: InlineQuery) -> None:
    query = (q.query or "").strip()
    if not is_allowed(q.from_user.id):
        return await q.answer(
            [InlineQueryResultArticle(
                id="denied",
                title="❌ Нет доступа",
                input_message_content=InputTextMessageContent(message_text="❌ Нет доступа к боту"),
            )],
            cache_time=300,
        )

    # --- Пустой запрос: топ-5 чаще всего ищут ---
    if not query:
        return await _inline_top(q)
    if not PROVIDERS:
        return await q.answer([], cache_time=1, switch_pm_text="Сервис поднимается…", switch_pm_parameter="ok")

    # --- Поиск с кэшем выдачи ---
    cache_key = f"{INLINE_LIMIT}:" + " ".join(query.casefold().split())
    cached = _cache_get(SEARCH_CACHE, cache_key, SEARCH_CACHE_TTL)
    if cached is not None:
        tracks = cached
    else:
        try:
            tracks = await _search_all_shared(query, INLINE_LIMIT)
        except Exception as e:
            log.warning("inline search failed: %s", e)
            return await q.answer(
                [], cache_time=5,
                switch_pm_text="🤕 Такое даже Бетховен бы не сочинил..", switch_pm_parameter="miss",
            )
        _cache_put(SEARCH_CACHE, cache_key, tracks, SEARCH_CACHE_TTL)

    if not tracks:
        return await q.answer(
            [], cache_time=60,
            switch_pm_text="🤕 Такое даже Бетховен бы не сочинил..", switch_pm_parameter="miss",
        )

    # Общее число найденных (до лимита): отдаём по оригинальной выдаче
    out = await _build_inline_results(tracks)
    return await q.answer(
        out, cache_time=120, is_personal=True,
        switch_pm_text=f"Поиск • Найдено: {len(tracks)} шт.", switch_pm_parameter="ok",
    )


async def _build_inline_results(tracks: list) -> list:
    """Кэш file_id -> мгновенное аудио; иначе прямая CDN-ссылка -> аудио;
    иначе карточка-диплинк. Ссылки резолвятся параллельно."""
    rows = ensure_tracks(tracks)
    need_link = [i for i, r in enumerate(rows) if not r["file_id"]]
    links: dict[int, str | None] = {}
    if need_link:
        found = await asyncio.gather(
            *(asyncio.to_thread(_direct_link_sync, tracks[i]) for i in need_link),
            return_exceptions=True,
        )
        links = {i: (None if isinstance(res, Exception) else res) for i, res in zip(need_link, found)}

    out = []
    for i, t in enumerate(tracks):
        row = rows[i]
        title = t.get("title") or "?"
        duration_ms = t.get("duration_ms") or 0
        caption = audio_caption(title, artists_of(t), human_duration(duration_ms), row["id"])
        if row["file_id"]:
            out.append(InlineQueryResultCachedAudio(
                id=f"tr{row['id']}",
                audio_file_id=row["file_id"],
                caption=caption,
                parse_mode="HTML",
            ))
        elif links.get(i):
            out.append(InlineQueryResultAudio(
                id=f"tr{row['id']}",
                audio_url=links[i],
                title=title,
                performer=artists_of(t),
                audio_duration=duration_ms // 1000,
                caption=caption,
                parse_mode="HTML",
            ))
        else:
            card = (
                f"{E('file')} <b>{html.escape(title)}</b>\n"
                f"{E('artist')} <i>{html.escape(artists_of(t))}</i>\n"
                f"{E('clock')} <code>{human_duration(duration_ms)}</code>\n\n"
                f"{E('search')} <a href=\"{deep_link(row['id'])}\">Найти трек по названию</a> — "
                f"бот пришлёт MP3."
            )
            out.append(InlineQueryResultArticle(
                id=f"tr{row['id']}",
                title=f"🎧 {track_label(t)}"[:64],
                description=f"⏱ {human_duration(duration_ms)} · нажмите — бот пришлёт MP3",
                thumbnail_url=inline_thumbnail_url(t),
                input_message_content=InputTextMessageContent(message_text=card, parse_mode="HTML"),
            ))
    return out


async def _inline_top(q: InlineQuery) -> None:
    """Пустой инлайн-запрос: топ-5 треков, которые ищут чаще всего."""
    if not PROVIDERS:
        return await q.answer([], cache_time=1, switch_pm_text="✨ Чаще всего ищут", switch_pm_parameter="top")
    cached = _cache_get(TOP_CACHE, "top", TOP_CACHE_TTL)
    tracks = cached
    if tracks is None:
        top = top_tracks(5)
        if not top:
            return await q.answer(
                [], cache_time=30,
                switch_pm_text="✨ Чаще всего ищут", switch_pm_parameter="top",
            )
        keys = [r["track_id"] for r in top if r.get("track_id")]
        try:
            fetched = await asyncio.to_thread(_tracks_by_ids_sync, keys, top)
        except Exception as e:
            log.warning("top fetch failed: %s", e)
            return await q.answer([], cache_time=10, switch_pm_text="✨ Чаще всего ищут", switch_pm_parameter="top")
        tracks = (fetched or [])[:5]
        _cache_put(TOP_CACHE, "top", tracks, TOP_CACHE_TTL)
    if not tracks:
        return await q.answer([], cache_time=30, switch_pm_text="✨ Чаще всего ищут", switch_pm_parameter="top")
    out = await _build_inline_results(tracks)
    await q.answer(out, cache_time=30, is_personal=True,
                   switch_pm_text="✨ Чаще всего ищут", switch_pm_parameter="top")


@dp.chosen_inline_result()
async def on_chosen(res) -> None:
    """Пользователь нажал инлайн-результат tr{id} — фиксируем популярность."""
    rid = (res.result_id or "")
    if rid.startswith("tr") and rid[2:].isdigit():
        asyncio.get_running_loop().run_in_executor(None, bump_hit, int(rid[2:]))


@dp.message(F.text & ~F.text.startswith("/"))
async def on_query(msg: Message) -> None:
    if not is_allowed(msg.from_user.id):
        return await msg.answer(f"{E('cross')} Нет доступа")
    query = msg.text.strip()
    if not query:
        return
    if not PROVIDERS:
        return await msg.answer(f"{E('load')} Сервис ещё поднимается, попробуй через минуту")

    status = await msg.answer(f"{E('search')} Ищу <i>{html.escape(query[:120])}</i>…")
    await msg.bot.send_chat_action(msg.chat.id, ChatAction.TYPING)

    cache_key = f"{RESULTS_LIMIT}:" + " ".join(query.casefold().split())
    tracks = _cache_get(SEARCH_CACHE, cache_key, SEARCH_CACHE_TTL)
    try:
        if tracks is None:
            tracks = await _search_all_shared(query, RESULTS_LIMIT)
            _cache_put(SEARCH_CACHE, cache_key, tracks, SEARCH_CACHE_TTL)
    except AudiusAuthError:
        return await status.edit_text(f"{E('cross')} <b>Ключ Audius API недействителен</b>")
    except Exception as e:
        log.exception("search failed")
        return await status.edit_text(
            f"{E('cross')} <b>Ошибка поиска</b>\n<i>{html.escape(str(e)[:200])}</i>"
        )

    if not tracks:
        return await status.edit_text(f"{E('cross')} <b>Ничего не найдено</b>")

    cleanup_cache()
    token = secrets.token_urlsafe(6)
    SEARCHES[token] = {"tracks": tracks, "user_id": msg.from_user.id, "ts": time.time()}

    await status.edit_text(
        info_text("Нашёл треки", "Выбери, какой отправить:") + f"\n\n<i>запрос: {html.escape(query[:120])}</i>",
        reply_markup=results_kb(token, tracks),
    )


@dp.callback_query(F.data.startswith("pick:"))
async def on_pick(cb: CallbackQuery) -> None:
    if not is_allowed(cb.from_user.id):
        return await cb.answer("Нет доступа", show_alert=True)

    _, token, idx_s = cb.data.split(":", 2)
    rec = SEARCHES.get(token)
    if not rec or rec["user_id"] != cb.from_user.id:
        return await cb.answer("Список устарел, поищи заново", show_alert=True)
    idx = int(idx_s)
    if idx >= len(rec["tracks"]):
        return await cb.answer("Трек недоступен", show_alert=True)

    track = rec["tracks"][idx]
    SEARCHES.pop(token, None)
    await cb.answer("Качаю…")
    asyncio.get_running_loop().run_in_executor(None, bump_hit, ensure_track(track)["id"])

    msg = cb.message
    try:
        await msg.edit_reply_markup(reply_markup=None)
    except Exception:
        pass

    status = await msg.answer(
        info_text("Скачиваю", f"{E('file')} <b>{html.escape(track_label(track))}</b>\n{E('load')} <i>качаю MP3 320 kbps…</i>")
    )
    await cb.bot.send_chat_action(msg.chat.id, ChatAction.RECORD_VOICE)

    row = ensure_track(track)
    try:
        ok = await send_track_audio(cb.bot, msg.chat.id, row, track=track, reply_to=None)
    except Exception:
        log.exception("download/send failed")
        ok = False
    if ok:
        try:
            await status.delete()
        except Exception:
            pass
    else:
        await status.edit_text(
            f"{E('cross')} <b>Не получилось.</b>\n<i>Попробуй ещё раз или другой трек</i>"
        )


# ====================== ЗАПУСК ======================

async def providers_init_loop() -> None:
    """Проверяем провайдеров; при сбое сети повторяем с backoff."""
    global PROVIDERS
    backoff = 5
    while True:
        try:
            PROVIDERS = await asyncio.to_thread(_init_providers)
            log.info("Провайдеры готовы: %s", ", ".join(PROVIDERS))
            # Прогреваем тяжёлые помощники (JVM/Node) в фоне, чтобы первый
            # поиск пользователя не ждал загрузку классов/модулей.
            for name in ("newpipe", "youtubejs"):
                client = PROVIDERS.get(name)
                starter = getattr(client, "start", None)
                if callable(starter):
                    threading.Thread(
                        target=starter, daemon=True, name=f"{name}-warmup",
                    ).start()
            ytmusic_client = PROVIDERS.get("ytmusic")
            warmup = getattr(ytmusic_client, "warmup", None)
            if callable(warmup):
                threading.Thread(
                    target=warmup, daemon=True, name="ytmusic-warmup",
                ).start()
            return
        except Exception as e:
            log.warning("Провайдеры недоступны (%s); повтор через %ss", e, backoff)
            await asyncio.sleep(backoff)
            backoff = min(backoff * 2, 60)


async def main() -> None:
    global _EMOJI, BOT_USERNAME, _BOT

    if not BOT_TOKEN:
        raise SystemExit("Не задан BOT_TOKEN")

    _EMOJI = _parse_emoji()
    db_init()

    bot = Bot(token=BOT_TOKEN, default=DefaultBotProperties(parse_mode="HTML"))
    _BOT = bot
    me = await bot.get_me()
    BOT_USERNAME = me.username or ""
    log.info("Бот @%s запущен. Доступ: %s", BOT_USERNAME, "всем" if not ALLOWED_USERS else sorted(ALLOWED_USERS))

    if WEBAPP_URL:
        try:
            await bot.set_chat_menu_button(
                menu_button=MenuButtonWebApp(text="Поиск музыки", web_app=WebAppInfo(url=WEBAPP_URL))
            )
            log.info("Кнопка меню: Mini App %s", WEBAPP_URL)
        except Exception as e:
            log.warning("не удалось обновить кнопку меню: %s", e)

    asyncio.create_task(providers_init_loop())
    try:
        _web_runner = await start_webapp()
        asyncio.create_task(temp_cleanup_loop())
    except Exception:
        _web_runner = None
        log.exception("Mini App web server не запустился")
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
