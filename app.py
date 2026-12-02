#!/usr/bin/env python3
"""Larder - a self-hosted video pantry on top of yt-dlp.

Downloads run on this machine into a library that streams to any browser,
plays offline as a PWA, and can be restocked nightly by your own LLM. One
admin password guards everything. Configuration is the block of constants
below (environment variables), overridable live from the Settings page
(see SETTINGS).
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import os
import re
import shutil
import secrets
import signal
import socket
import sqlite3
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import zoneinfo
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse, parse_qs

import reco

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import (FileResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, StreamingResponse)
from fastapi.staticfiles import StaticFiles
from starlette.background import BackgroundTask

# ----------------------------------------------------------------- config --
def _env(name, default, cast=str):
    raw = os.environ.get(name)
    if raw is None or raw == "":
        return default
    if cast is bool:
        return raw.lower() in ("1", "true", "yes", "on")
    return cast(raw)


def _env_list(name: str) -> list[str]:
    """A list from the environment, items separated by ';'."""
    return [t.strip() for t in (os.environ.get(name) or "").split(";") if t.strip()]


BASE = Path(__file__).resolve().parent
TEMP_DIR = Path(_env("YTDL_DOWNLOADS_DIR", str(BASE / "downloads")))
DB_PATH = Path(_env("YTDL_DB_PATH", str(BASE / "history.db")))
STATIC = BASE / "static"

HOST = "0.0.0.0"
PORT = _env("YTDL_PORT", 8231, int)
# Optional extra fence: which client addresses may connect at all. Off by
# default because it is not a security boundary on its own: behind Docker's
# port publishing or a reverse proxy every client shows up as the proxy's
# address. The admin login is the real gate.
ALLOWED_CIDRS = [c.strip() for c in _env(
    "YTDL_ALLOWED_CIDRS", "0.0.0.0/0,::/0").split(",") if c.strip()]
# Require sign-in for watching too, not only for changing things. Turn off
# only on a network where everyone may browse the library.
AUTH_READS = _env("YTDL_AUTH_READS", True, bool)
# Reverse proxies whose X-Forwarded-For / -Proto headers are believed, comma
# separated ("*" = any; only when nothing but the proxy can reach the app).
TRUSTED_PROXIES = _env("YTDL_TRUSTED_PROXIES", "127.0.0.1")
# Host names the app answers to, comma separated ("*" = any). Setting it
# stops DNS-rebinding pages from talking to the app.
ALLOWED_HOSTS = [h.strip() for h in _env("YTDL_ALLOWED_HOSTS", "*").split(",") if h.strip()]

MAX_CONCURRENT = _env("YTDL_MAX_CONCURRENT", 2, int)
MIN_FREE_GB = _env("YTDL_MIN_FREE_GB", 10, float)
LIBRARY_MAX_GB = _env("YTDL_LIBRARY_MAX_GB", 40, float)
LIBRARY_TTL_DAYS = _env("YTDL_LIBRARY_TTL_DAYS", 30, int)
PROBE_TIMEOUT = 180         # seconds for a metadata probe
MAX_PLAYLIST_ITEMS = 200    # guard against enqueuing an enormous playlist

HOME = Path.home()
# Auto-detect yt-dlp + ffmpeg on PATH; fall back to ~/.local/bin. Override with
# YTDL_YTDLP / YTDL_FFMPEG_DIR if they live somewhere unusual.
YTDLP = _env("YTDL_YTDLP", shutil.which("yt-dlp") or str(HOME / ".local" / "bin" / "yt-dlp"))
_ffmpeg = shutil.which("ffmpeg")
FFMPEG_DIR = _env("YTDL_FFMPEG_DIR", str(Path(_ffmpeg).parent) if _ffmpeg else (HOME / ".local" / "bin"))
# bgutil PO-token provider (the compose file runs one as a sidecar). Empty
# means none: yt-dlp then works without PO tokens, which YouTube may throttle.
POT_PROVIDER = _env("YTDL_POT_PROVIDER", "")
POT_ARGS = (["--extractor-args", f"youtubepot-bgutilhttp:base_url={POT_PROVIDER}"]
            if POT_PROVIDER else [])

# Google rate-limits residential IPv6 prefixes far harder than IPv4: over v6
# many hosts get "Sign in to confirm you're not a bot" on every video while
# the identical request over v4 succeeds. Set False on an IPv6-only host.
FORCE_IPV4 = _env("YTDL_FORCE_IPV4", True, bool)
NET_ARGS = ["--force-ipv4"] if FORCE_IPV4 else []

if FORCE_IPV4:
    # urllib has no --force-ipv4; filter the resolver instead so thumbnail
    # and metadata fetches never touch the bot-walled IPv6 path either
    _orig_getaddrinfo = socket.getaddrinfo

    def _ipv4_first(host, port, family=0, *args, **kwargs):
        results = _orig_getaddrinfo(host, port, family, *args, **kwargs)
        v4 = [r for r in results if r[0] == socket.AF_INET]
        return v4 or results

    socket.getaddrinfo = _ipv4_first

# ------------------------------------------------------- recommendations --
LLM_BASE_URL = _env("YTDL_LLM_URL", "http://host.docker.internal:11434/v1")
LLM_MODEL = _env("YTDL_LLM_MODEL", "")
EMBED_URL = _env("YTDL_EMBED_URL", "http://host.docker.internal:11434/v1")
RECO_ENABLED = _env("YTDL_RECO_ENABLED", False, bool)
RECO_MAX_ITEMS_PER_RUN = _env("YTDL_RECO_MAX_ITEMS", 8, int)
RECO_AUTO_PICKS = _env("YTDL_RECO_AUTO_PICKS", 2, int)   # auto-download this many; offer the rest
RECO_MAX_GB_PER_RUN = _env("YTDL_RECO_MAX_GB", 15, float)
RECO_SPACING_MIN = _env("YTDL_RECO_SPACING_MIN", 20, int)   # gap between auto
RECO_OLD_DAYS = _env("YTDL_RECO_OLD_DAYS", 60, int)         # older needs high confidence
RECO_MIN_SECONDS = _env("YTDL_RECO_MIN_SECONDS", 180, int)  # no Shorts in auto-picks
LIVE_MAX_GB = _env("YTDL_LIVE_MAX_GB", 25, float)           # auto-stop a recording here
RECO_STATE: dict = {"running": False, "last": None, "next": None}

# newer knobs, only ever set from the Settings page or env
RECO_TIME = _env("YTDL_RECO_TIME", "00:30")
RECO_TZ = _env("YTDL_RECO_TZ", "UTC")
RATE_LIMIT_MB = _env("YTDL_RATE_LIMIT_MB", 0, float)           # 0 = no limit
DEFAULT_MAX_HEIGHT = _env("YTDL_DEFAULT_MAX_HEIGHT", 0, int)    # 0 = best available
DEFAULT_AUDIO_KBPS = _env("YTDL_DEFAULT_AUDIO_KBPS", 192, int)
SUBS_DEFAULT = _env("YTDL_SUBS", True, bool)           # captions for new downloads
EMBED_SUBS = _env("YTDL_EMBED_SUBS", True, bool)       # merge them into the mp4
# Caption languages, ';'-separated, e.g. "en;ar". The first is used for every
# video; a video spoken in one of the others gets captions in that language.
SUB_LANGS = _env_list("YTDL_SUB_LANGS") or ["en"]
PREBURN = _env("YTDL_PREBURN", False, bool)             # render the subtitled copy ahead of time
BURN_CACHE_GB = _env("YTDL_BURN_CACHE_GB", 30, float)  # budget for those rendered copies
# The Learn lane: a second recommender for videos to learn from, on its own
# tab. It takes a SHARE of the nightly auto-downloads instead of adding more,
# and keeps a taste of its own (gather_learn_taste). The built-in topic lists
# are empty on purpose: what someone wants to learn is theirs to say.
LEARN_ENABLED = _env("YTDL_LEARN_ENABLED", False, bool)
LEARN_SHARE = _env("YTDL_LEARN_SHARE", 3, int)          # 1 in N auto-downloads
LEARN_TOPICS = _env_list("YTDL_LEARN_TOPICS")
LEARN_STYLE = _env_list("YTDL_LEARN_STYLE")
LEARN_AVOID = _env_list("YTDL_LEARN_AVOID")

# ------------------------------------------------------------- settings --
# Everything the Settings page can change. This list is the one description
# of each setting: the page renders from it and the server validates against
# it. A value saved on the page beats the env var, which beats the built-in
# default. Saving rebinds the module global named in "glob" (or the reco.*
# attribute); the code reads those at call time, so most settings are live
# for free. The few that are not (worker count, the nightly schedule, the AI
# health probe, eviction) get a hook in apply_settings.
SETTING_GROUPS = [
    ("library", "Library & disk"), ("downloads", "Downloads"),
    ("reco", "Recommender"), ("learn", "Learn"), ("ai", "AI connection"),
    ("captions", "Captions"),
]
HEIGHT_CHOICES = [(0, "Best available"), (1080, "1080p"),
                  (720, "720p"), (480, "480p"), (360, "360p")]
KBPS_CHOICES = [(k, f"{k} kbps") for k in (128, 192, 256, 320)]
SHARE_CHOICES = [(4, "1 in 4"), (3, "1 in 3"), (2, "1 in 2"), (1, "All of them")]


def _S(key, group, label, kind, glob, env="", **kw) -> dict:
    return {"key": key, "group": group, "label": label, "kind": kind,
            "glob": glob, "env": env, **kw}


SETTINGS = [
    _S("library_max_gb", "library", "Library cap", "float", "LIBRARY_MAX_GB",
       "YTDL_LIBRARY_MAX_GB", min=1, max=100000, unit="GB", danger=True,
       help="The library never grows past this. Making it smaller removes videos right away."),
    _S("min_free_gb", "library", "Keep free on disk", "float", "MIN_FREE_GB",
       "YTDL_MIN_FREE_GB", min=1, max=100000, unit="GB", danger=True,
       help="Room left for everything else on this disk. Downloads wait, and videos are removed, to keep it."),
    _S("library_ttl_days", "library", "Old after", "int", "LIBRARY_TTL_DAYS",
       "YTDL_LIBRARY_TTL_DAYS", min=1, max=3650, unit="days",
       help="When space is needed, videos older than this go first. Liked videos never count as old, and nothing is removed only for being old."),

    _S("default_max_height", "downloads", "Default quality", "choice", "DEFAULT_MAX_HEIGHT",
       "YTDL_DEFAULT_MAX_HEIGHT", choices=HEIGHT_CHOICES,
       help="For nightly picks and playlist adds, and preselected on Add. YouTube caps H.264, the format every phone plays smoothly, at 1080p."),
    _S("default_audio_kbps", "downloads", "MP3 bitrate", "choice", "DEFAULT_AUDIO_KBPS",
       "YTDL_DEFAULT_AUDIO_KBPS", choices=KBPS_CHOICES),
    _S("max_concurrent", "downloads", "Parallel downloads", "int", "MAX_CONCURRENT",
       "YTDL_MAX_CONCURRENT", min=1, max=6),
    _S("rate_limit_mb", "downloads", "Speed limit", "float", "RATE_LIMIT_MB",
       "YTDL_RATE_LIMIT_MB", min=0, max=1000, unit="MB/s",
       help="0 means no limit. Applies to downloads that start after saving."),
    _S("live_max_gb", "downloads", "Live recording cap", "float", "LIVE_MAX_GB",
       "YTDL_LIVE_MAX_GB", min=1, max=1000, unit="GB",
       help="A live recording stops by itself at this size."),

    _S("reco_enabled", "reco", "Nightly picks", "bool", "RECO_ENABLED", "YTDL_RECO_ENABLED"),
    _S("reco_time", "reco", "Runs at", "time", "RECO_TIME", "YTDL_RECO_TIME"),
    _S("reco_tz", "reco", "Timezone", "tz", "RECO_TZ", "YTDL_RECO_TZ"),
    _S("reco_items", "reco", "Suggestions per run", "int", "RECO_MAX_ITEMS_PER_RUN",
       "YTDL_RECO_MAX_ITEMS", min=1, max=8,
       help="The best few download by themselves; the rest wait on the Add tab."),
    _S("reco_auto_picks", "reco", "Auto-downloads per run", "int", "RECO_AUTO_PICKS",
       "YTDL_RECO_AUTO_PICKS", min=0, max=8),
    _S("reco_max_gb", "reco", "Budget per run", "float", "RECO_MAX_GB_PER_RUN",
       "YTDL_RECO_MAX_GB", min=0.5, max=500, unit="GB",
       help="Auto-downloads stop once a run has used this much."),
    _S("reco_spacing_min", "reco", "Gap between auto-downloads", "int", "RECO_SPACING_MIN",
       "YTDL_RECO_SPACING_MIN", min=0, max=240, unit="min"),
    _S("reco_min_minutes", "reco", "Shortest video", "int", "RECO_MIN_SECONDS",
       "YTDL_RECO_MIN_SECONDS", min=0, max=60, unit="min", scale=60,
       help="Shorter videos are never auto-picked, so no Shorts."),
    _S("reco_old_days", "reco", "Old video bar", "int", "RECO_OLD_DAYS",
       "YTDL_RECO_OLD_DAYS", min=1, max=3650, unit="days",
       help="Videos older than this are only auto-picked when the ranker is sure."),

    _S("learn_enabled", "learn", "Learning picks", "bool", "LEARN_ENABLED", "YTDL_LEARN_ENABLED",
       help="Videos picked to teach you something. They live on the Learn tab, apart from the fun ones."),
    _S("learn_share", "learn", "Learning share", "choice", "LEARN_SHARE", "YTDL_LEARN_SHARE",
       choices=SHARE_CHOICES,
       help="How many of the nightly auto-downloads are learning videos. The rest stay fun."),
    _S("learn_topics", "learn", "Topics", "lines", "LEARN_TOPICS", "YTDL_LEARN_TOPICS",
       limit=12, help="What you want to learn, one per line."),
    _S("learn_style", "learn", "Creators you learn well from", "lines", "LEARN_STYLE",
       "YTDL_LEARN_STYLE", limit=12,
       help="One per line. Picks aim for their style, not only their channels."),
    _S("learn_avoid", "learn", "Never pick", "lines", "LEARN_AVOID", "YTDL_LEARN_AVOID",
       limit=12, help="Subjects or names kept out of learning picks, one per line."),

    _S("llm_url", "ai", "Server URL", "url", "LLM_BASE_URL", "YTDL_LLM_URL",
       help="Any OpenAI-compatible server: LM Studio, llama.cpp, Ollama, vLLM."),
    _S("llm_model", "ai", "Chat model", "model", "LLM_MODEL", "YTDL_LLM_MODEL", of="llm_url"),
    _S("embed_url", "ai", "Embeddings URL", "url", "EMBED_URL", "YTDL_EMBED_URL",
       help="Often the same server as above."),
    _S("embed_model", "ai", "Embedding model", "model", "reco.EMBED_MODEL",
       "YTDL_EMBED_MODEL", of="embed_url"),
    _S("api_key", "ai", "API key", "secret", "reco.API_KEY", "YTDL_LLM_API_KEY",
       help="Optional. Sent to both servers as a Bearer token. Stored on this server, never shown again."),

    _S("subs_default", "captions", "Captions for new downloads", "bool", "SUBS_DEFAULT", "YTDL_SUBS"),
    _S("sub_langs", "captions", "Caption languages", "lines", "SUB_LANGS", "YTDL_SUB_LANGS",
       limit=6,
       help="Two-letter codes, one per line, e.g. en. The first is used for every video; "
            "a video spoken in one of the others gets captions in that language."),
    _S("embed_subs", "captions", "Merge captions into the video file", "bool", "EMBED_SUBS",
       "YTDL_EMBED_SUBS",
       help="So players like VLC show them too. Turning it off leaves files already merged as they are."),
    _S("preburn", "captions", "Burn captions in ahead of time", "bool", "PREBURN",
       "YTDL_PREBURN",
       help="Each new download also gets a copy with the captions drawn into the picture, "
            "rendered in the background at low priority, so saving it with subtitles is instant."),
    _S("burn_cache_gb", "captions", "Space for subtitled copies", "float", "BURN_CACHE_GB",
       "YTDL_BURN_CACHE_GB", min=0, max=100000, unit="GB",
       help="Over this, the subtitled copies saved least recently are removed. The videos "
            "themselves are never touched, and a removed copy renders again when asked for."),
]
SETTING = {s["key"]: s for s in SETTINGS}
reco.API_KEY = _env("YTDL_LLM_API_KEY", "")

PROGRESS_TEMPLATE = (
    "PROG|%(progress.status)s|%(progress.downloaded_bytes)s"
    "|%(progress.total_bytes)s|%(progress.total_bytes_estimate)s"
    "|%(progress.speed)s|%(progress.eta)s|%(info.format_id)s"
)

# ------------------------------------------------------------- app state --
JOBS: dict[str, dict] = {}          # id -> job dict, the live view
PROCS: dict[str, asyncio.subprocess.Process] = {}
LISTENERS: set[asyncio.Queue] = set()
STREAMING: dict[str, float] = {}    # jobs being sent right now, never evict these
QUEUE: asyncio.Queue | None = None
_NETS = [ipaddress.ip_network(c) for c in ALLOWED_CIDRS]


# ------------------------------------------------------------------- db ---
_db: sqlite3.Connection | None = None

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id           TEXT PRIMARY KEY,
    url          TEXT NOT NULL,
    title        TEXT,
    thumbnail    TEXT,
    duration     INTEGER,
    profile      TEXT,
    status       TEXT,
    stage        TEXT,
    percent      REAL,
    speed        REAL,
    eta          INTEGER,
    downloaded   INTEGER,
    total        INTEGER,
    filename     TEXT,
    filesize     INTEGER,
    delivered_count INTEGER DEFAULT 0,
    last_access  REAL,
    channel_id   TEXT,
    channel_name TEXT,
    video_id     TEXT,
    source       TEXT DEFAULT 'user',
    note         TEXT,
    rating       INTEGER,
    series       TEXT,
    part_no      INTEGER,
    part_total   INTEGER,
    category     TEXT,
    listenable   INTEGER,
    saved_phone  REAL,
    saved_pc     REAL,
    position     REAL,
    completed    INTEGER,
    subs         TEXT,
    error        TEXT,
    created_at   REAL,
    finished_at  REAL,
    delivered_at REAL
);
CREATE TABLE IF NOT EXISTS playlists (
    id TEXT PRIMARY KEY, name TEXT, created_at REAL, position INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS playlist_items (
    playlist_id TEXT, job_id TEXT, position INTEGER, added_at REAL,
    PRIMARY KEY (playlist_id, job_id)
);
CREATE TABLE IF NOT EXISTS prefs (
    id         TEXT PRIMARY KEY,
    text       TEXT,          -- what the user said, verbatim-ish
    polarity   TEXT,          -- 'less' or 'more'
    terms      TEXT,          -- JSON list of keywords this rule targets
    created_at REAL,
    active     INTEGER DEFAULT 1
);
CREATE TABLE IF NOT EXISTS reco_seen (
    video_id     TEXT PRIMARY KEY,
    title        TEXT,
    channel      TEXT,
    channel_id   TEXT,
    suggested_at REAL,
    outcome      TEXT,
    reason       TEXT,
    duration     INTEGER
);
CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value      TEXT,
    updated_at REAL
);
CREATE TABLE IF NOT EXISTS settings_log (
    id  INTEGER PRIMARY KEY AUTOINCREMENT,
    at  REAL,
    key TEXT,
    old TEXT,
    new TEXT
);
CREATE TABLE IF NOT EXISTS admin (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    pass_hash  TEXT NOT NULL,
    created_at REAL
);
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,
    created_at REAL,
    last_seen  REAL,
    ip         TEXT,
    agent      TEXT
);
CREATE TABLE IF NOT EXISTS kv (
    key   TEXT PRIMARY KEY,       -- small app state that is not a setting
    value TEXT                    -- JSON
);
CREATE TABLE IF NOT EXISTS learn_time (
    hour INTEGER PRIMARY KEY,     -- unix time // 3600; the page sums hours into local weeks
    secs REAL                     -- seconds of learning video actually played
);
CREATE TABLE IF NOT EXISTS builds (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id     TEXT,              -- the video it came from (the file may be gone later)
    video_id   TEXT,
    source     TEXT,              -- that video's title, so the card outlives it
    what       TEXT,              -- what the user will build, their own words
    hint       TEXT,              -- the local AI's suggestion, read from the captions
    hint_at    REAL,              -- last time a hint was tried
    state      TEXT,              -- pending | planned | blind | proved | skipped
    created_at REAL,
    updated_at REAL,              -- a planned build untouched for 14 days shows as parked
    built_at   REAL,              -- first time it was built (blind or proved)
    proved_at  REAL
);
"""


# ----------------------------------------------------------------- shows ---
# One special arrives under three different title shapes:
#     "X | The Special Part 3 | Some Comedian Stand Up"
#     "X | The Special (Part 9 of 14) | Some Comedian Stand Up"
#     "X | The Special | Some Comedian Stand Up"
# The first version of this only understood the first shape, so a 38-item playlist
# landed as 11 grouped clips and 27 loose ones. Matching a part number per title
# cannot work. What actually identifies a show is a pipe-segment that RECURS across
# that channel's titles, with the part number as optional extra. Channel boilerplate
# ("Some Comedian Stand Up") recurs too, so anything present on ~every title the
# channel has is excluded. On that 38-item playlist this groups all 38 and
# reports the real gap.
_PAREN_RE = re.compile(
    r"^(?P<name>.*?)\s*\(\s*(?:part|pt|ep|episode|vol|volume)\.?\s*(?P<n>\d{1,3})"
    r"\s*(?:of\s*(?P<tot>\d{1,3}))?\s*\)\s*$", re.I)
_TRAIL_RE = re.compile(
    r"^(?P<name>.*?)[\s\-:]*\b(?:part|pt|p|vol|volume|season|episode|ep|chapter|ch)\b\.?"
    r"\s*(?P<n>\d{1,3})\s*$", re.I)
# " - " too ("Training - Using Convolutional Neural Networks ... p. 3"),
# but only spaced, so "Spider-Man" or "2-1" stay whole
_SEG_SPLIT = re.compile(r"\s*[|\u2013\u2014]\s*|\s+-\s+")


def _segments(title: str) -> list[str]:
    return [x.strip() for x in _SEG_SPLIT.split(title or "") if x.strip()]


def _parse_segment(seg: str) -> tuple[str, int | None, int | None]:
    """(base name, part number, part total) for one title segment."""
    for rx in (_PAREN_RE, _TRAIL_RE):
        m = rx.match(seg)
        if m and len((m.group("name") or "").strip()) >= 3:
            tot = m.groupdict().get("tot")
            return m.group("name").strip(), int(m.group("n")), int(tot) if tot else None
    return seg, None, None


def recompute_shows(conn: sqlite3.Connection) -> int:
    """Re-derive series/part_no/part_total for the whole library.

    Not a pure per-title function: deciding which segment names the show needs to
    see what else that channel has, so this runs over everything at once. Cheap
    (a few hundred rows) and idempotent, so it just runs again after each download.
    """
    rows = conn.execute(
        "SELECT id, title, channel_name, playlist_id, playlist_title, playlist_index, "
        "playlist_count FROM jobs WHERE status='done' AND title IS NOT NULL").fetchall()
    by_channel: dict[str, list] = {}
    for r in rows:
        by_channel.setdefault(r["channel_name"] or "?", []).append(r)

    updates: list[tuple] = []
    for ch, items in by_channel.items():
        counts: dict[str, int] = {}
        for r in items:
            for seg in _segments(r["title"]):
                base, _, _ = _parse_segment(seg)
                counts[base.lower()] = counts.get(base.lower(), 0) + 1
        ceiling = len(items) * 0.9          # above this it is channel boilerplate
        for r in items:
            best = None
            for seg in _segments(r["title"]):
                base, part, tot = _parse_segment(seg)
                c = counts.get(base.lower(), 0)
                if c >= 2 and c <= ceiling and len(base) >= 4:
                    if best is None or c > best[3]:
                        best = (base, part, tot, c)
            updates.append((best[0] if best else None,
                            best[1] if best else None,
                            best[2] if best else None, r["id"]))

    # Two numbering schemes can share one name. "(Part 3 of 14)" can be
    # clip 3 of the first special, while "The Special Part 3" is the THIRD
    # SPECIAL, split into 11 clips of its own. Grouping both as "part 3" showed a
    # single part with 12 items and sent the missing-part search to the wrong
    # special. An episode index is unique per item, so when 3+ distinct clips share
    # one part number WITHOUT an "of N" total, that number names a sub-work.
    shared: dict[tuple, int] = {}
    for series, part, total, _ in updates:
        if series and part is not None and total is None:
            shared[(series, part)] = shared.get((series, part), 0) + 1
    split = {k for k, n in shared.items() if n >= 3}
    if split:
        updates = [(f"{series} Part {part}", None, None, jid)
                   if series and total is None and (series, part) in split
                   else (series, part, total, jid)
                   for series, part, total, jid in updates]
    # A YouTube playlist is the uploader saying "these go together, in this order",
    # which beats anything guessed from titles. A 72-video course can land with no
    # series at all: " - " separators, "p.6" numbering, and part 1 titled
    # differently from the rest. Two or more owned items from one playlist = a series.
    per_pl: dict[str, int] = {}
    for r in rows:
        if r["playlist_id"] and r["playlist_title"]:
            per_pl[r["playlist_id"]] = per_pl.get(r["playlist_id"], 0) + 1
    by_id = {r["id"]: r for r in rows}
    updates = [(by_id[jid]["playlist_title"], by_id[jid]["playlist_index"],
                by_id[jid]["playlist_count"], jid)
               if per_pl.get(by_id[jid]["playlist_id"] or "", 0) >= 2
               else (series, part, total, jid)
               for series, part, total, jid in updates]
    conn.executemany(
        "UPDATE jobs SET series=?, part_no=?, part_total=? WHERE id=?", updates)
    conn.commit()
    # The UI reads JOBS, not SQLite. Writing only the table left items that
    # finished after startup grouped on disk but series=None in memory, so "play
    # in order" silently skipped them. Sync, and push anything that moved.
    for series, part, total, jid in updates:
        j = JOBS.get(jid)
        if j is None:
            continue
        if (j.get("series"), j.get("part_no"), j.get("part_total")) != (series, part, total):
            j["series"], j["part_no"], j["part_total"] = series, part, total
            try:
                broadcast(j)
            except Exception:
                pass              # at startup there are no listeners yet
    return sum(1 for u in updates if u[0])


def db() -> sqlite3.Connection:
    global _db
    if _db is None:
        _db = sqlite3.connect(DB_PATH, check_same_thread=False)
        _db.row_factory = sqlite3.Row
        _db.executescript(SCHEMA)
        # migrate databases written before the library existed
        have = {r["name"] for r in _db.execute("PRAGMA table_info(jobs)")}
        for col, decl in (("delivered_count", "INTEGER DEFAULT 0"),
                          ("last_access", "REAL"),
                          ("channel_id", "TEXT"),
                          ("channel_name", "TEXT"),
                          ("video_id", "TEXT"),
                          ("source", "TEXT DEFAULT 'user'"),
                          ("note", "TEXT"),
                          ("rating", "INTEGER"),
                          ("series", "TEXT"),
                          ("part_no", "INTEGER"),
                          ("part_total", "INTEGER"),
                          ("category", "TEXT"),
                          ("listenable", "INTEGER"),
                          ("saved_phone", "REAL"),
                          ("saved_pc", "REAL"),
                          ("position", "REAL"),
                          ("completed", "INTEGER"),
                          ("subs", "TEXT"),
                          ("music_tag", "TEXT"),
                          ("subs_embedded", "REAL"),
                          ("subs_lang", "TEXT"),
                          ("lang", "TEXT"),
                          ("playlist_id", "TEXT"),
                          ("playlist_title", "TEXT"),
                          ("playlist_index", "INTEGER"),
                          ("playlist_count", "INTEGER"),
                          ("lane", "TEXT"),             # 'learn' or NULL (fun)
                          ("pace_at", "REAL"),          # earliest start the pacer allows
                          ("completed_at", "REAL")):    # first time watched to the end
            if col not in have:
                _db.execute(f"ALTER TABLE jobs ADD COLUMN {col} {decl}")
        seen_cols = {r["name"] for r in _db.execute("PRAGMA table_info(reco_seen)")}
        if "channel_id" not in seen_cols:
            _db.execute("ALTER TABLE reco_seen ADD COLUMN channel_id TEXT")
        if "reason" not in seen_cols:
            _db.execute("ALTER TABLE reco_seen ADD COLUMN reason TEXT")
        if "duration" not in seen_cols:
            _db.execute("ALTER TABLE reco_seen ADD COLUMN duration INTEGER")
        if "lane" not in seen_cols:
            _db.execute("ALTER TABLE reco_seen ADD COLUMN lane TEXT")
        if "topic" not in seen_cols:
            _db.execute("ALTER TABLE reco_seen ADD COLUMN topic TEXT")   # which learn topic it serves
        _db.commit()
        got = recompute_shows(_db)
        print(f"[shows] grouped {got} items into shows", flush=True)
    return _db


def persist(job: dict) -> None:
    cols = ("id url title thumbnail duration profile status stage percent speed eta "
            "downloaded total filename filesize delivered_count last_access "
            "channel_id channel_name video_id source note rating error "
            "created_at finished_at delivered_at subs subs_lang lang "
            "playlist_id playlist_title playlist_index playlist_count pace_at lane").split()
    row = {c: job.get(c) for c in cols}
    row["profile"] = json.dumps(job.get("profile") or {})
    # UPSERT, not INSERT OR REPLACE. REPLACE deletes the row and inserts a fresh
    # one, so every column NOT in this list - series, part_no, part_total,
    # category, listenable, saved_phone, saved_pc - was reset to NULL on each
    # rating, play or status change, so rated items lost their category on
    # disk. Those columns are owned by their own UPDATE
    # paths; this only ever touches the download-lifecycle columns it lists.
    db().execute(
        f"INSERT INTO jobs ({','.join(cols)}) "
        f"VALUES ({','.join(':' + c for c in cols)}) "
        f"ON CONFLICT(id) DO UPDATE SET "
        f"{','.join(f'{c}=excluded.{c}' for c in cols if c != 'id')}",
        row,
    )
    db().commit()


def load_jobs() -> None:
    for row in db().execute("SELECT * FROM jobs ORDER BY created_at DESC LIMIT 500"):
        job = dict(row)
        try:
            job["profile"] = json.loads(job.get("profile") or "{}")
        except json.JSONDecodeError:
            job["profile"] = {}
        # mid-download does not survive a restart; merely queued does
        if job["status"] in ("running", "processing"):
            job["status"] = "error"
            job["error"] = "interrupted by server restart"
        JOBS[job["id"]] = job


def kv_get(key: str, default=None):
    r = db().execute("SELECT value FROM kv WHERE key=?", (key,)).fetchone()
    if not r:
        return default
    try:
        return json.loads(r["value"])
    except (TypeError, json.JSONDecodeError):
        return default


def kv_set(key: str, value) -> None:
    db().execute("INSERT INTO kv (key, value) VALUES (?,?) "
                 "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                 (key, json.dumps(value)))
    db().commit()


def learn_course() -> str:
    """The one series the user is working through on the Learn tab ('' = none)."""
    return kv_get("learn_course", "") or ""


def is_learn(job: dict, course: str | None = None) -> bool:
    """Learning material: picked by the learn lane, moved there by hand, or a
    part of the current course. `course` saves a lookup inside loops."""
    if job.get("lane") == "learn":
        return True
    course = learn_course() if course is None else course
    return bool(course) and job.get("series") == course


# ------------------------------------------------------------- helpers ----
import html as _html


def clean_vtt(raw: str) -> str:
    """Turn YouTube's auto-caption VTT into something a browser renders cleanly.

    The raw files break two ways: inline word-timing tags (<00:..><c>word</c>)
    that flicker the caption as it builds, and `align:start position:0%` cue
    settings that shove the text off-screen in a native <track>. This strips
    both, de-dupes the rolling word-by-word cues into whole lines, decodes HTML
    entities, drops '>>' speaker markers, and rebuilds plain bottom-centre cues."""
    def strip(t):
        t = re.sub(r'<\d{2}:\d{2}:\d{2}\.\d{3}>', '', t)
        return re.sub(r'</?c[^>]*>', '', t)

    def secs(t):
        h, m, sec = t.split(":"); return int(h) * 3600 + int(m) * 60 + float(sec)

    cues, start, end, buf = [], None, None, []
    for line in raw.splitlines():
        m = re.match(r'(\d{2}:\d{2}:\d{2}\.\d{3}) --> (\d{2}:\d{2}:\d{2}\.\d{3})', line)
        if m:
            if start is not None:
                cues.append((start, end, buf))
            start, end, buf = m.group(1), m.group(2), []
        elif line.strip() == "WEBVTT" or line.startswith(("Kind:", "Language:", "NOTE")):
            continue
        elif start is not None and strip(line).strip():
            buf.append(strip(line))
    if start is not None:
        cues.append((start, end, buf))

    out: list[list] = []
    for s0, e0, lines in cues:
        text = _html.unescape(lines[-1]).strip() if lines else ""
        text = re.sub(r'^(>>+\s*)+', '', text)
        text = re.sub(r'\s+', ' ', text).strip()
        if not text:
            continue
        if out:
            prev = out[-1]
            if text == prev[2]:
                prev[1] = e0; continue
            if text.startswith(prev[2]):
                prev[2] = text; prev[1] = e0; continue
        out.append([s0, e0, text])
    out = [c for c in out
           if not (secs(c[1]) - secs(c[0]) < 0.4 and len(c[2].split()) <= 2)]

    body = ["WEBVTT", ""]
    for s0, e0, text in out:
        body += [f"{s0} --> {e0}", text, ""]
    return "\n".join(body)


# Captions follow the spoken language when it is one of your caption
# languages (SUB_LANGS); everything else gets the first one. The spoken
# language is yt-dlp's `language` field (the audio track YouTube marks
# "original"), stored in the lang column. It is NOT the presence of a
# "<lang>-orig" track: YouTube AI-dubs videos and every dub gets its own
# "<lang>-orig" transcript, so one video can carry twenty of them.
LANG_META = {
    "en": ("eng", "English"), "ar": ("ara", "Arabic"), "de": ("deu", "German"),
    "es": ("spa", "Spanish"), "fr": ("fra", "French"), "it": ("ita", "Italian"),
    "pt": ("por", "Portuguese"), "nl": ("nld", "Dutch"), "ru": ("rus", "Russian"),
    "uk": ("ukr", "Ukrainian"), "pl": ("pol", "Polish"), "tr": ("tur", "Turkish"),
    "fa": ("fas", "Persian"), "ur": ("urd", "Urdu"), "hi": ("hin", "Hindi"),
    "bn": ("ben", "Bengali"), "id": ("ind", "Indonesian"), "ms": ("msa", "Malay"),
    "vi": ("vie", "Vietnamese"), "th": ("tha", "Thai"), "ja": ("jpn", "Japanese"),
    "ko": ("kor", "Korean"), "zh": ("zho", "Chinese"), "he": ("heb", "Hebrew"),
    "sv": ("swe", "Swedish"), "no": ("nor", "Norwegian"), "da": ("dan", "Danish"),
    "fi": ("fin", "Finnish"), "el": ("ell", "Greek"), "cs": ("ces", "Czech"),
    "ro": ("ron", "Romanian"), "hu": ("hun", "Hungarian"),
}


def lang_meta(code: str | None) -> tuple[str, str]:
    """('ara', 'Arabic') for 'ar'; ('und', 'XX') for a code we do not know."""
    code = (code or "").lower()
    return LANG_META.get(code, ("und", code.upper() or "Captions"))


def sub_langs() -> list[str]:
    """The caption languages from settings, cleaned: two or three letter
    codes only (they end up in yt-dlp's arguments), first one is the
    fallback, never empty."""
    out = []
    for c in SUB_LANGS:
        c = str(c).strip().lower()
        if re.fullmatch(r"[a-z]{2,3}", c) and c not in out:
            out.append(c)
    return out or ["en"]


# Only the original audio, never a dub. Videos without dubs have no "original"
# in their notes, so every selector falls back to its unfiltered twin.
ORIG_AUDIO = "[format_note*=original]"


def sub_lang_args(lang: str | None) -> list[str]:
    """Which caption tracks to ask YouTube for. A new download does not know
    its language yet (yt-dlp reports it in the same run that fetches the
    captions), so it asks for all of them and finalize_subs keeps the right
    one. The other languages' -orig tracks go first: auto-translated tracks
    are throttled far harder, and --ignore-errors lets them fail alone."""
    langs = sub_langs()
    fallback, others = langs[0], langs[1:]
    spoken = _spoken(lang)
    if spoken is None:
        return ["--sub-langs", ",".join([f"{c}-orig" for c in others] + [f"{fallback}.*"])]
    if spoken in others:
        return ["--sub-langs", f"{spoken}-orig,{spoken}"]
    return ["--sub-langs", f"{fallback}.*"]


def _spoken(lang: str | None) -> str | None:
    """'en-US' -> 'en', 'ar' -> 'ar', None/'NA' -> None."""
    primary = (lang or "").split("-")[0].lower()
    return primary if primary and primary != "na" else None


def _vtt_lang(p: Path) -> str:
    """'<title> [id].ar-orig.vtt' -> 'ar', '... .en-US.vtt' -> 'en'."""
    return p.name[:-len(".vtt")].rsplit(".", 1)[-1].split("-")[0].lower()


def _sub_pool(raws: list[Path], lang: str | None) -> list[Path]:
    """The raw tracks that match the spoken language, best first."""
    langs = sub_langs()
    fallback = langs[0]
    spoken = _spoken(lang)
    if spoken is None:
        # rows from before lang was recorded: a lone "<lang>-orig" means that
        # was the speech; a dubbed video brings one per dub
        origs = {_vtt_lang(p) for p in raws if p.name.endswith("-orig.vtt")}
        spoken = next(iter(origs)) if len(origs) == 1 else fallback
    want = spoken if spoken in langs else fallback
    own = [p for p in raws if _vtt_lang(p) == want]
    if own:
        # -orig is the transcript of the original audio. The plain track can be
        # a translation of a dub's transcript, so -orig goes first.
        own.sort(key=lambda q: (not q.name.endswith("-orig.vtt"), -q.stat().st_size))
        return own
    if want != fallback:
        # speech in one of your languages but no track in it: the fallback
        # language's translation of it
        fb = [p for p in raws if _vtt_lang(p) == fallback]
        fb.sort(key=lambda q: (q.name.endswith("-orig.vtt"), -q.stat().st_size))
        return fb
    return []


def finalize_subs(directory: Path, lang: str | None = None) -> tuple[str | None, str | None]:
    """Pick the best raw .vtt in a job dir for the spoken language `lang`
    (yt-dlp's language field), clean it, and write <id>.clean.vtt.
    Returns (cleaned file name, language): what the subs and subs_lang columns
    should hold. Language is None when only an old cleaned file is there."""
    raws = [p for p in directory.glob("*.vtt") if not p.name.endswith(".clean.vtt")]
    pool = _sub_pool(raws, lang)
    if not pool:
        done = list(directory.glob("*.clean.vtt"))
        return (done[0].name, None) if done else (None, None)
    lang = _vtt_lang(pool[0]) if _vtt_lang(pool[0]) in sub_langs() else sub_langs()[0]
    try:
        cleaned = clean_vtt(pool[0].read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return pool[0].name, lang      # better the raw than nothing
    target = directory / (directory.name + ".clean.vtt")
    target.write_text(cleaned, encoding="utf-8")
    return target.name, lang


def job_dir(job_id: str) -> Path:
    return TEMP_DIR / job_id


def free_gb() -> float:
    return shutil.disk_usage(TEMP_DIR).free / 1024**3


def kill_tree(proc: asyncio.subprocess.Process, sig=signal.SIGTERM) -> None:
    """yt-dlp spawns ffmpeg as a child; killing only yt-dlp orphans the ffmpeg
    pass, which then keeps writing gigabytes with nothing tracking it."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), sig)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except ProcessLookupError:
            pass


def sweep_orphans() -> None:
    """Drop staged directories that no longer back a deliverable job."""
    if not TEMP_DIR.exists():
        return
    for d in TEMP_DIR.iterdir():
        if not d.is_dir():
            continue
        job = JOBS.get(d.name)
        if not job or job.get("status") != "done":
            shutil.rmtree(d, ignore_errors=True)
        else:
            for pat in ("*.embedtmp.mp4",               # a restart mid-embed
                        ".burn-*.part.mp4", ".burn-*.err.log", ".burn-*.vtt"):   # or mid-render
                for f in d.glob(pat):
                    f.unlink(missing_ok=True)


def remove_files(job_id: str) -> None:
    shutil.rmtree(job_dir(job_id), ignore_errors=True)


def library_entries() -> list[dict]:
    """Jobs that actually hold a file on disk right now."""
    out = []
    for job in JOBS.values():
        if job.get("status") == "done" and job.get("filename"):
            if (job_dir(job["id"]) / job["filename"]).exists():
                out.append(job)
    return out


def library_bytes() -> int:
    return sum(j.get("filesize") or 0 for j in library_entries())


def reco_outcome(job: dict, outcome: str) -> None:
    """An auto-pick the user fetched is a like; one they never touched is a
    rejection. This is the whole feedback loop."""
    if job.get("source") == "auto" and job.get("video_id"):
        db().execute("UPDATE reco_seen SET outcome=? WHERE video_id=?",
                     (outcome, job["video_id"]))
        db().commit()


def reco_forget(job: dict) -> None:
    """A failed auto download is not a taste signal. Clear its ledger slot so
    the recommender may offer the video again, instead of a transient network
    error becoming a permanent ban."""
    if job.get("source") == "auto" and job.get("video_id"):
        db().execute("DELETE FROM reco_seen WHERE video_id=? AND outcome='queued'",
                     (job["video_id"],))
        db().commit()


def remember_seen(job: dict) -> None:
    """Permanent seen-it ledger. Deleting a row must never let the recommender
    re-suggest the same video, and an explicit rating must survive deletion
    with the right sign instead of being flattened into a rejection."""
    vid = job.get("video_id")
    if not vid:
        return
    rating = job.get("rating") or 0
    if job.get("status") == "error" and not rating:
        reco_forget(job)          # failed, unrated: no signal, no ban
        return
    if rating == 1:
        outcome = "liked"
    elif rating == -1:
        outcome = "rejected"
    elif job.get("source") == "auto" and not (job.get("delivered_count") or 0):
        outcome = "rejected"      # an auto-pick never touched is still a miss
    else:
        outcome = "removed"       # neutral: no signal, just never again
    # the lane travels with the verdict, so a deleted tutorial stays a
    # learning signal and never lands in the fun taste
    db().execute(
        "INSERT INTO reco_seen (video_id, title, channel, channel_id, "
        "suggested_at, outcome, lane) VALUES (?,?,?,?,?,?,?) "
        "ON CONFLICT(video_id) DO UPDATE SET outcome=excluded.outcome, "
        "channel_id=COALESCE(excluded.channel_id, reco_seen.channel_id), "
        "lane=COALESCE(excluded.lane, reco_seen.lane)",
        (vid, job.get("title"), job.get("channel_name"),
         job.get("channel_id"), time.time(), outcome,
         "learn" if is_learn(job) else None))
    db().commit()


def evict(job_id: str, reason: str) -> None:
    remove_files(job_id)
    job = JOBS.get(job_id)
    if job:
        if not (job.get("delivered_count") or 0) and not job.get("rating"):
            reco_outcome(job, "rejected")
        job.update(status="evicted", stage="", error=reason)
        persist(job)
        broadcast(job)


def eviction_order(candidates: list[dict], ttl_days: float | None = None) -> list[dict]:
    """What dies first. The rule is that anything you actually pulled down to
    a device outlives anything you queued and never collected.

        1. past the age limit      oldest first
        2. never delivered         oldest first
        3. delivered               least recently fetched first
    """
    cutoff = time.time() - (LIBRARY_TTL_DAYS if ttl_days is None else ttl_days) * 86400
    stale, never, used = [], [], []
    for j in candidates:
        done_at = j.get("finished_at") or j.get("created_at") or 0
        if done_at < cutoff and (j.get("rating") or 0) != 1:
            stale.append(j)     # rated-up items never age out, only cap pressure
        elif not (j.get("delivered_count") or 0):
            never.append(j)
        else:
            used.append(j)
    stale.sort(key=lambda j: j.get("finished_at") or 0)
    never.sort(key=lambda j: j.get("finished_at") or 0)
    used.sort(key=lambda j: ((j.get("rating") or 0) == 1,
                             j.get("last_access") or j.get("delivered_at") or 0))
    return stale + never + used


def make_room(needed: int, protect: set[str]) -> bool:
    """Free enough space for `needed` more bytes, or refuse.

    Feasibility is decided BEFORE anything is deleted. An earlier version
    evicted one item at a time and only gave up once the library was empty,
    so an impossible request destroyed the whole library on its way to
    returning False. Two ways that fired: a download larger than the cap, and
    a disk shortage caused by files outside the library, which the 30 minute
    sweeper would hit on a timer.

    The two limits are not the same kind of thing:
      cap   - library policy; evicting always helps.
      floor - a disk condition; evicting helps only up to the library's own
              bytes, and not at all if the space went elsewhere.
    """
    cap = int(LIBRARY_MAX_GB * 1024**3)
    floor = int(MIN_FREE_GB * 1024**3)
    # A cap of 170 GB on a 61 GB disk is not a policy, it is a promise the disk
    # cannot keep: the library fills to the cap, free drops under the floor, and
    # every worker waits for space that eviction was never going to recover.
    total = shutil.disk_usage(TEMP_DIR).total
    cap = max(1024**3, min(cap, int(total - floor - 1024**3)))
    now = time.time()
    live = {k for k, t in STREAMING.items() if now - t < 6 * 3600} | EMBEDDING

    candidates = [j for j in library_entries()
                  if j["id"] not in protect and j["id"] not in live]
    evictable = sum(j.get("filesize") or 0 for j in candidates)
    pinned = library_bytes() - evictable        # protected or mid-transfer
    free = shutil.disk_usage(TEMP_DIR).free

    if pinned + needed > cap:
        return False        # too big for the cap even with the library empty
    if (free + evictable) - needed < floor:
        return False        # the disk cannot get there by evicting anything

    # only now, knowing it will work, release the minimum required
    order = eviction_order(candidates)
    while order and (library_bytes() + needed > cap
                     or shutil.disk_usage(TEMP_DIR).free - needed < floor):
        evict(order.pop(0)["id"], "evicted to make room for a newer download")
    return (library_bytes() + needed <= cap
            and shutil.disk_usage(TEMP_DIR).free - needed >= floor)


def enforce_library(protect: set[str] | None = None) -> None:
    make_room(0, protect or set())


def entry_url(entry: dict, parent: dict) -> str | None:
    """Flat playlist entries do not always carry a usable url."""
    for key in ("webpage_url", "url"):
        val = entry.get(key)
        if val and str(val).startswith("http"):
            return val
    vid = entry.get("id")
    if vid and (parent.get("extractor_key") or "").lower().startswith("youtube"):
        return f"https://www.youtube.com/watch?v={vid}"
    return None


def validate_url(raw: str) -> str:
    """Allow only http/https pointing at a public address.

    Stops the box being pointed at services on its own network. This is a
    resolve-time check, so it does not defeat DNS rebinding; it defeats the
    obvious cases, which is what it is for.
    """
    raw = (raw or "").strip()
    if not raw:
        raise HTTPException(400, "empty url")
    parsed = urlparse(raw)
    if parsed.scheme not in ("http", "https"):
        raise HTTPException(400, "only http and https urls are accepted")
    host = parsed.hostname
    if not host:
        raise HTTPException(400, "url has no host")
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        raise HTTPException(400, f"cannot resolve host: {host}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if _not_public(ip):
            raise HTTPException(400, f"refusing to fetch a private address ({ip})")
    return raw


def _not_public(ip) -> bool:
    # is_global is False for RFC1918, loopback, link-local and the CGNAT
    # range Tailscale uses (100.64.0.0/10), which is_private does not cover
    return (not ip.is_global or ip.is_private or ip.is_loopback or ip.is_link_local
            or ip.is_reserved or ip.is_multicast)


def is_public_http(url: str) -> bool:
    try:
        validate_url(url)
        return True
    except HTTPException:
        return False


class _PublicRedirects(urllib.request.HTTPRedirectHandler):
    """Follow a redirect only to another public http(s) address."""
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not is_public_http(newurl):
            raise urllib.error.URLError("redirect to a non-public address")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


_public_opener = urllib.request.build_opener(_PublicRedirects)


def build_format(profile: dict) -> str:
    """H.264 video with AAC audio, or mp3 for audio jobs. Nothing else.

    AV1 and VP9 are deliberately gone. The download was never the problem:
    phones have no hardware decoder for AV1, so a 1440p60 AV1 file plays back
    stuttering while the file itself is perfect. H.264 is the one video codec
    every phone decodes in hardware. YouTube caps it at 1080p, which is the
    price, and it is worth paying for playback that works.
    """
    if profile.get("mode") == "audio":
        return f"ba{ORIG_AUDIO}/ba/b"   # best audio in; ffmpeg re-encodes to mp3

    # an explicit choice (including null = best) wins; jobs that never chose,
    # like nightly picks and playlist adds, get the house default
    height = profile["max_height"] if "max_height" in profile else DEFAULT_MAX_HEIGHT
    h = f"[height<={int(height)}]" if height else ""
    return "/".join([
        f"bv*[vcodec^=avc1]{h}+ba[ext=m4a]{ORIG_AUDIO}",   # the wanted case
        f"bv*[vcodec^=avc1]{h}+ba[ext=m4a]",   # no dubs, so no "original" label
        f"bv*[vcodec^=avc1]{h}+ba",
        f"b[vcodec^=avc1]{h}",                 # pre-merged H.264
        f"bv*{h}+ba[ext=m4a]",                 # last resort: no H.264 exists
        f"b{h}",
        "b",
    ])


def fetch_thumb(job: dict) -> bool:
    """Cache the thumbnail next to the media, so browsing the shelf never
    makes the viewer's browser talk to YouTube."""
    target = job_dir(job["id"]) / "thumb.jpg"
    if target.exists():
        return True
    url = job.get("thumbnail")
    if not url or not target.parent.exists() or not is_public_http(url):
        return False
    try:
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with _public_opener.open(req, timeout=10) as r:
            if not (r.headers.get("Content-Type") or "").startswith("image/"):
                return False
            data = r.read(8 * 1024**2 + 1)
        if data and len(data) <= 8 * 1024**2:
            target.write_bytes(data)
            return True
    except Exception:
        pass
    return False


async def thumb_backfill() -> None:
    await asyncio.sleep(3)
    for job in list(JOBS.values()):
        if job.get("status") == "done":
            await asyncio.to_thread(fetch_thumb, job)


def yt_video_id(url: str) -> str | None:
    m = re.search(r"(?:v=|youtu\.be/|/shorts/|/live/)([A-Za-z0-9_-]{11})", url or "")
    return m.group(1) if m else None


def new_job(url: str, profile: dict, title=None, thumbnail=None, duration=None,
            channel_id=None, channel_name=None, video_id=None,
            source="user", note=None, playlist=None, lane=None) -> dict:
    playlist = playlist or {}
    job = {
        "id": uuid.uuid4().hex[:12],
        "url": url,
        "title": title or url,
        "thumbnail": thumbnail,
        "duration": duration,
        "profile": profile,
        "status": "queued",
        "stage": "",
        "percent": 0.0,
        "speed": None,
        "eta": None,
        "downloaded": 0,
        "total": 0,
        "filename": None,
        "filesize": None,
        "delivered_count": 0,
        "last_access": None,
        "channel_id": channel_id,
        "channel_name": channel_name,
        "video_id": video_id or yt_video_id(url),
        "source": source,
        "note": note,
        "rating": None,
        "error": None,
        "created_at": time.time(),
        "finished_at": None,
        "delivered_at": None,
        "playlist_id": playlist.get("id"),
        "playlist_title": playlist.get("title"),
        "playlist_index": playlist.get("index"),
        "playlist_count": playlist.get("count"),
        "lane": lane,
    }
    JOBS[job["id"]] = job
    persist(job)
    return job


# ------------------------------------------------------------- events -----
def broadcast(job: dict) -> None:
    payload = json.dumps({"type": "job", "job": public(job)})
    for q in list(LISTENERS):
        try:
            q.put_nowait(payload)
        except asyncio.QueueFull:
            pass


def public(job: dict) -> dict:
    out = {k: v for k, v in job.items()}
    out["can_download"] = job["status"] == "done" and bool(job.get("filename"))
    out["can_requeue"] = job["status"] in ("evicted", "error", "cancelled")
    return out


# ------------------------------------------------------------- probing ----
async def run_ytdlp_json(args: list[str], timeout: int = PROBE_TIMEOUT) -> dict:
    proc = await asyncio.create_subprocess_exec(
        YTDLP, "--ffmpeg-location", FFMPEG_DIR, "--no-color", "--no-warnings",
        *POT_ARGS, *NET_ARGS, "-J", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
    )
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise HTTPException(504, "probe timed out")
    if proc.returncode != 0:
        tail = (err or b"").decode("utf-8", "replace").strip().splitlines()
        raise HTTPException(400, tail[-1] if tail else "yt-dlp failed to read that url")
    try:
        return json.loads(out.decode("utf-8", "replace"))
    except json.JSONDecodeError:
        raise HTTPException(502, "could not parse yt-dlp output")


def summarise_formats(info: dict) -> dict:
    """Pull the picker's options out of a real format list, so the UI only
    ever offers resolutions and codecs this video actually has."""
    heights, codecs, rows = set(), set(), []
    for f in info.get("formats") or []:
        vcodec = (f.get("vcodec") or "none")
        acodec = (f.get("acodec") or "none")
        if vcodec != "none" and f.get("height"):
            heights.add(int(f["height"]))
            if vcodec.startswith("av01"):
                codecs.add("av1")
            elif vcodec.startswith(("vp9", "vp09")):
                codecs.add("vp9")
            elif vcodec.startswith("avc1"):
                codecs.add("h264")
        size = f.get("filesize") or f.get("filesize_approx")
        rows.append({
            "format_id": f.get("format_id"),
            "ext": f.get("ext"),
            "height": f.get("height"),
            "fps": f.get("fps"),
            "vcodec": None if vcodec == "none" else vcodec,
            "acodec": None if acodec == "none" else acodec,
            "filesize": size,
            "note": f.get("format_note"),
        })
    return {
        "heights": sorted(heights, reverse=True),
        "codecs": sorted(codecs),
        "formats": rows,
    }


# ------------------------------------------------------------- worker -----
async def run_job(job: dict) -> None:
    jid = job["id"]
    directory = job_dir(jid)
    directory.mkdir(parents=True, exist_ok=True)

    fmt = build_format(job["profile"])
    audio_only = job["profile"].get("mode") == "audio"
    is_live = bool(job["profile"].get("live"))

    cmd = [
        YTDLP,
        "--ffmpeg-location", FFMPEG_DIR,
        "--no-color", "--newline", "--no-playlist",
        "-f", fmt,
        "--retries", "10", "--fragment-retries", "10",
        # a speed limit is per connection, so it only holds with one of them
        "--concurrent-fragments", "1" if RATE_LIMIT_MB > 0 else "4",
        *(["--limit-rate", f"{RATE_LIMIT_MB:g}M"] if RATE_LIMIT_MB > 0 else []),
        "--progress-template", PROGRESS_TEMPLATE,
        # ask yt-dlp for the expected total before the first byte, so overall
        # progress has a fixed denominator instead of a per-stream one
        "--no-simulate", "--print", "before_dl:YTTOTAL|%(filesize_approx)s|%(filesize)s",
        # language = the original audio's, which picks the caption track
        "--print", "before_dl:YTMETA|%(channel_id)s|%(language)s|%(channel)s",
        # --print forces quiet mode, which silences BOTH the progress stream and
        # the [Merger]/[Remux] lines the stage labels read. Put them back.
        "--no-quiet", "--progress",
        *POT_ARGS, *NET_ARGS,
        "-o", str(directory / "%(title)s [%(id)s].%(ext)s"),
    ]
    if not audio_only:
        # belt and braces: merge into mp4, and remux anything that still is not
        cmd += ["--merge-output-format", "mp4", "--remux-video", "mp4"]
    if not audio_only and not is_live and job["profile"].get("subs", SUBS_DEFAULT):
        # Captions as a sidecar .vtt (prefer real subs, fall back to YouTube's
        # auto ones; in the spoken language when it is one of yours, see sub_lang_args).
        # WebVTT because an HTML5 <track> renders it reliably, unlike embedded
        # mov_text which browsers treat inconsistently.
        cmd += ["--write-subs", "--write-auto-subs", *sub_lang_args(job.get("lang")),
                "--convert-subs", "vtt",
                # yt-dlp treats a failed subtitle fetch as FATAL for the whole
                # video unless errors are ignored; YouTube's caption endpoint
                # rate-limits (429) long before the video one does, and that
                # killed four downloads. With this a missing caption is a
                # warning, the video lands, subs stay NULL and the backfill
                # fetches them later when the limit clears.
                "--ignore-errors"]
    if is_live:
        # a stopped recording must be a playable file, not a .part corpse
        cmd += ["--no-part"]
        if job["profile"].get("from_start"):
            # docs say YouTube-only, but measured on a Twitch in-progress VOD
            # it pulls from the broadcast start at ~40x realtime (30 min of
            # footage in under a minute). Applies to both platforms.
            cmd += ["--live-from-start"]
    if audio_only:
        # YouTube never serves mp3, so this is always a real re-encode
        bitrate = job["profile"].get("audio_quality")
        bitrate = bitrate if bitrate in (128, 192, 256, 320) else DEFAULT_AUDIO_KBPS
        cmd += ["-x", "--audio-format", "mp3", "--audio-quality", f"{bitrate}K"]
    if job["profile"].get("embed_metadata"):
        # this makes ffmpeg rewrite the entire container, so it is opt-in:
        # on a multi-GB file it costs a full read and write for a title tag
        cmd += ["--embed-metadata", "--embed-chapters"]
    cmd.append(job["url"])

    job.update(status="running", stage="starting", error=None)
    persist(job); broadcast(job)

    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        start_new_session=True,          # own process group, so kill_tree works
    )
    PROCS[jid] = proc

    async def pump_stderr() -> str:
        chunks = []
        assert proc.stderr
        async for line in proc.stderr:
            chunks.append(line.decode("utf-8", "replace"))
        return "".join(chunks)

    async def live_watch():
        """ffmpeg's live downloader emits no progress lines, so progress and
        the size/disk guards come from watching the file itself grow."""
        while proc.returncode is None:
            await asyncio.sleep(10)
            try:
                size = sum(f.stat().st_size for f in directory.iterdir() if f.is_file())
            except OSError:
                continue
            job["downloaded"] = size
            if job["status"] == "running" and not job.get("_stop"):
                job["stage"] = "recording live"
                over = size > LIVE_MAX_GB * 1024**3
                low = shutil.disk_usage(TEMP_DIR).free < MIN_FREE_GB * 1024**3
                if over or low:
                    job["_stop"] = True
                    job["stage"] = ("stopping: size cap reached" if over
                                    else "stopping: disk floor reached")
                    kill_tree(proc, signal.SIGINT)
            broadcast(job)

    live_watcher = asyncio.create_task(live_watch()) if is_live else None
    stderr_task = asyncio.create_task(pump_stderr())
    last_push = 0.0
    seen_streams: list[str] = []
    refused = False
    expected_total = 0      # whole-job size, from yt-dlp before downloading
    banked = 0              # bytes of streams that already finished
    cur_dl = cur_total = 0  # the stream in flight
    assert proc.stdout

    async for raw in proc.stdout:
        line = raw.decode("utf-8", "replace").strip()
        if line.startswith("PROG|"):
            parts = line.split("|")
            if len(parts) < 7:
                continue
            _, status, dl, total, total_est, speed, eta, *rest = parts

            def num(v, cast=float):
                try:
                    return cast(v)
                except (TypeError, ValueError):
                    return None

            downloaded = num(dl, int) or 0
            grand = num(total, int) or num(total_est, int) or 0
            fid = rest[0] if rest else ""
            if fid and fid != "NA" and fid not in seen_streams:
                # a new stream began: bank the last one so the running total
                # never collapses back to the size of the small audio stream
                banked += cur_total or cur_dl
                cur_dl = cur_total = 0
                seen_streams.append(fid)
            cur_dl = downloaded
            cur_total = max(grand, downloaded)
            if status == "finished":
                cur_dl = cur_total
            job["downloaded"] = banked + cur_dl
            job["total"] = expected_total or (banked + cur_total)
            job["percent"] = (round(min(job["downloaded"] / job["total"], 1.0) * 100, 1)
                              if job["total"] else 0.0)
            job["speed"] = num(speed)
            job["eta"] = num(eta, int)
            # yt-dlp fetches video first, then audio, so position tells us which
            label = "audio" if audio_only else {0: "video", 1: "audio"}.get(
                seen_streams.index(fid) if fid in seen_streams else -1, "stream")
            job["stage"] = ("recording live" if is_live
                            else f"downloading {label}")
            if status == "finished":
                job["stage"] = "stream complete"
            # a live stream has no known end: enforce the size cap and the
            # disk floor DURING the recording, stopping gracefully (SIGINT so
            # ffmpeg finalises the file) instead of erroring it away
            if is_live and not job.get("_stop"):
                over_cap = job["downloaded"] > LIVE_MAX_GB * 1024**3
                low_disk = shutil.disk_usage(TEMP_DIR).free < MIN_FREE_GB * 1024**3
                if over_cap or low_disk:
                    job["_stop"] = True
                    job["stage"] = ("stopping: size cap reached" if over_cap
                                    else "stopping: disk floor reached")
                    kill_tree(proc, signal.SIGINT)
            now = time.time()
            if now - last_push > 0.4 or status == "finished":
                last_push = now
                broadcast(job)
        elif line.startswith("YTMETA|"):
            _, cid, lang, cname = line.split("|", 3)
            if cid and cid != "NA":
                job["channel_id"] = cid
            if _spoken(lang):
                job["lang"] = lang
            if cname and cname != "NA":
                job["channel_name"] = cname
        elif line.startswith("YTTOTAL|"):
            for candidate in line.split("|")[1:]:
                try:
                    expected_total = max(expected_total, int(float(candidate)))
                except (TypeError, ValueError):
                    continue
            # now that the size is known, evict older items to fit it
            if expected_total and not make_room(expected_total, {jid}):
                job.update(status="error", stage="", speed=None, eta=None,
                           error=f"needs {expected_total / 1024**3:.1f} GB, which "
                                 f"will not fit under the {LIBRARY_MAX_GB} GB library "
                                 f"cap and the {MIN_FREE_GB} GB disk floor")
                refused = True
                kill_tree(proc)
                persist(job); broadcast(job)
                break
        elif line.startswith("[Merger]"):
            job.update(status="processing", stage="merging streams", speed=None, eta=None)
            broadcast(job)
        elif line.startswith(("[VideoRemuxer]", "[Remux]")):
            job.update(status="processing", stage="remuxing to mp4", speed=None, eta=None)
            broadcast(job)
        elif line.startswith(("[Metadata]", "[EmbedChapters]", "[ffmpeg]")):
            job.update(status="processing", stage="writing metadata", speed=None, eta=None)
            broadcast(job)

    rc = await proc.wait()
    stderr_text = await stderr_task
    if live_watcher:
        live_watcher.cancel()
    PROCS.pop(jid, None)
    stopped = bool(job.pop("_stop", False))

    if job["status"] == "cancelled" or refused:
        shutil.rmtree(directory, ignore_errors=True)
        persist(job); broadcast(job)
        return

    if rc != 0 and not stopped:
        tail = [l for l in stderr_text.strip().splitlines() if l.strip()]
        job.update(status="error", stage="",
                   error=tail[-1] if tail else f"yt-dlp exited {rc}")
        reco_forget(job)
        shutil.rmtree(directory, ignore_errors=True)
        persist(job); broadcast(job)
        return

    files = [p for p in directory.iterdir() if p.is_file() and not p.name.endswith(".part")]
    if not files:
        job.update(status="error", error="download finished but produced no file")
        persist(job); broadcast(job)
        return

    final = max(files, key=lambda p: p.stat().st_size)
    if is_live and final.suffix.lower() != ".mp3":
        # Live HLS fragments carry the stream's running clock, so a recording
        # of a stream that had been live 3.5h starts at PTS 3:28:00: players
        # then show hours of phantom duration and seeking breaks. A plain
        # stream-copy remux resets timestamps to zero and fronts the moov
        # atom so browser seeking works. Costs seconds, fixes everything.
        target = final.with_name(final.stem + ".fixed.mp4")
        rmx = await asyncio.create_subprocess_exec(
            str(Path(FFMPEG_DIR) / "ffmpeg"), "-y", "-loglevel", "error",
            "-i", str(final), "-c", "copy", "-avoid_negative_ts", "make_zero",
            "-movflags", "+faststart", str(target))
        if await rmx.wait() == 0 and target.exists() and target.stat().st_size:
            final.unlink(missing_ok=True)
            final = target.rename(target.with_name(
                target.name.replace(".fixed.mp4", ".mp4"))) or target.with_name(
                target.name.replace(".fixed.mp4", ".mp4"))
    # auto-subs arrive raw (flickery inline tags + off-screen cue settings);
    # finalize_subs cleans them into <id>.clean.vtt for the player.
    subs, subs_lang = finalize_subs(directory, job.get("lang"))
    job.update(status="done", stage="", percent=100.0, speed=None, eta=None,
               filename=final.name, filesize=final.stat().st_size,
               subs=subs, subs_lang=subs_lang, finished_at=time.time())
    if job["title"] == job["url"]:
        job["title"] = final.stem
    persist(job); broadcast(job)
    kick_embed()          # bake its captions into the mp4 for downloads
    kick_preburn()        # and render the subtitled copy before anyone asks
    # a new arrival can turn loose clips into a recognised show, so regroup
    try:
        recompute_shows(db())
    except Exception as exc:
        print(f"[shows] regroup after download failed: {exc}", flush=True)
    await asyncio.to_thread(fetch_thumb, job)
    enforce_library(protect={jid})
    schedule_classify()      # tag it (and any backlog) without a manual tap


WORKERS: dict[int, asyncio.Task] = {}
BUSY: set[int] = set()


def resize_workers() -> None:
    """Match the worker pool to MAX_CONCURRENT. Idle extras are cancelled
    while they wait on the queue (nothing is lost: they hold no job); busy
    ones finish their download and leave at the top of their loop."""
    for n in range(MAX_CONCURRENT):
        t = WORKERS.get(n)
        if t is None or t.done():
            WORKERS[n] = asyncio.create_task(worker(n))
    for n, t in list(WORKERS.items()):
        if n >= MAX_CONCURRENT and n not in BUSY:
            t.cancel()
            WORKERS.pop(n, None)


async def worker(n: int) -> None:
    assert QUEUE
    while True:
        if n >= MAX_CONCURRENT:
            WORKERS.pop(n, None)       # the pool shrank while this one was busy
            return
        jid = await QUEUE.get()
        BUSY.add(n)
        job = JOBS.get(jid)
        try:
            if not job or job["status"] != "queued":
                continue
            stalled = False
            while free_gb() < MIN_FREE_GB:
                if not stalled:
                    print(f"[queue] {jid} waiting for disk: {free_gb():.1f}G free, "
                          f"floor {MIN_FREE_GB}G", flush=True)
                    stalled = True
                job.update(stage=f"waiting for disk (< {MIN_FREE_GB}G free)")
                broadcast(job)
                await asyncio.sleep(30)
                if JOBS.get(jid, {}).get("status") == "cancelled":
                    break
            if JOBS.get(jid, {}).get("status") == "cancelled":
                continue
            await run_job(job)
        except Exception as exc:                       # never let a worker die
            if job:
                job.update(status="error", error=f"{type(exc).__name__}: {exc}")
                persist(job); broadcast(job)
        finally:
            BUSY.discard(n)
            QUEUE.task_done()


def diversify(picks: list[dict], limit: int) -> list[dict]:
    """One pick per channel while alternatives exist. The prompt asks for
    variety, but a prompt is a request and this is a rule: one strong rating
    must never turn a whole run into clones of itself."""
    out, used = [], set()
    for p in picks:
        key = p.get("channel_id") or p.get("channel")
        if key not in used:
            out.append(p)
            used.add(key)
        if len(out) >= limit:
            return out
    for p in picks:
        if p not in out:
            out.append(p)
        if len(out) >= limit:
            break
    return out[:limit]


async def channel_uploads(cid: str) -> list[dict]:
    """Latest uploads for one channel. YouTube's RSS feeds can 404 for every
    channel from some addresses, so this rides yt-dlp's hardened path instead:
    PO tokens, forced IPv4, JS runtime, same as every download."""
    info = await run_ytdlp_json(["--flat-playlist", "--playlist-items", "1:12",
                                 f"https://www.youtube.com/channel/{cid}/videos"])
    channel = info.get("channel") or info.get("uploader") or "?"
    out = []
    for pos, e in enumerate(info.get("entries") or []):
        if e and e.get("id"):
            out.append({"video_id": e["id"], "title": e.get("title") or "",
                        "channel": e.get("channel") or channel,
                        "channel_id": cid, "pos": pos,
                        "duration": e.get("duration"),
                        "why": f"new upload from {channel}"})
    return out


async def delayed_enqueue(jid: str, delay: float) -> None:
    """Paced auto-downloads: one starts every RECO_SPACING_MIN minutes, so a
    batch of 8 trickles out over hours instead of hammering YouTube in one
    burst, which is what got this connection flagged in the first place."""
    await asyncio.sleep(delay)
    job = JOBS.get(jid)
    if job and job.get("status") == "queued":
        job["stage"] = ""
        print(f"[queue] paced start {jid}", flush=True)
        assert QUEUE
        QUEUE.put_nowait(jid)
        broadcast(job)


# ------------------------------------------------------------ taste ---
def expire_stale_suggestions(days: int = 14) -> int:
    """An auto-pick downloaded but never opened for `days` is a rejection.

    Without this, ignored picks sat in the ledger as 'queued' forever and
    never became a negative because the only path to 'rejected' was eviction.
    Recording them turns silent ignores into the signal the picker needs, and
    feeds the LLM's 'avoid' list."""
    cutoff = time.time() - days * 86400
    rows = db().execute(
        "SELECT video_id FROM jobs WHERE source='auto' AND status='done' "
        "AND (delivered_count IS NULL OR delivered_count=0) "
        "AND (rating IS NULL OR rating=0) "
        "AND finished_at IS NOT NULL AND finished_at < ? AND video_id IS NOT NULL",
        (cutoff,)).fetchall()
    n = 0
    for r in rows:
        cur = db().execute("UPDATE reco_seen SET outcome='rejected' "
                           "WHERE video_id=? AND outcome='queued'", (r["video_id"],))
        n += cur.rowcount
    if n:
        db().commit()
    return n


def _embed_ok() -> bool:
    try:
        reco.embed(EMBED_URL, ["search_query: ping"], timeout=5)
        return True
    except Exception:
        return False


_embed_probe: dict = {"t": 0.0, "ok": False}
_embed_probe_task: "asyncio.Task | None" = None


async def _refresh_embed_ok() -> None:
    _embed_probe["ok"] = await asyncio.to_thread(_embed_ok)


def embed_ok_cached() -> bool:
    """The stats box polls every 5 s. Probing inline blocked the event loop
    for the full 5 s timeout whenever the embed box was down, so every page
    load queued behind it. Probe off-loop at most once an hour instead."""
    global _embed_probe_task
    now = time.time()
    if now - _embed_probe["t"] > 3600 and not (_embed_probe_task and not _embed_probe_task.done()):
        _embed_probe["t"] = now
        _embed_probe_task = asyncio.create_task(_refresh_embed_ok())
    return _embed_probe["ok"]


def reco_hitrate(days: int = 30) -> dict:
    """How well auto-picks actually land, so every change to the picker is
    measurable instead of a matter of opinion."""
    since = time.time() - days * 86400
    row = db().execute(
        "SELECT COUNT(*) n, "
        "  SUM(CASE WHEN delivered_count>0 THEN 1 ELSE 0 END) opened, "
        "  SUM(CASE WHEN rating=1 THEN 1 ELSE 0 END) liked, "
        "  SUM(CASE WHEN rating=-1 THEN 1 ELSE 0 END) disliked "
        "FROM jobs WHERE source='auto' AND status IN ('done','evicted') "
        "AND finished_at IS NOT NULL AND finished_at >= ?", (since,)).fetchone()
    n = row["n"] or 0
    return {"window_days": days, "picked": n,
            "opened": row["opened"] or 0, "liked": row["liked"] or 0,
            "disliked": row["disliked"] or 0,
            "open_rate": round((row["opened"] or 0) / n, 3) if n else None}


def load_prefs(active_only: bool = True) -> list[dict]:
    q = "SELECT id, text, polarity, terms, created_at, active FROM prefs"
    if active_only:
        q += " WHERE active=1"
    q += " ORDER BY created_at DESC"
    out = []
    for r in db().execute(q):
        try:
            terms = json.loads(r["terms"] or "[]")
        except Exception:
            terms = []
        out.append({"id": r["id"], "text": r["text"], "polarity": r["polarity"],
                    "terms": terms, "created_at": r["created_at"], "active": r["active"]})
    return out


def add_pref(text: str, polarity: str, terms: list[str]) -> dict:
    pid = uuid.uuid4().hex[:12]
    polarity = "more" if polarity == "more" else "less"
    db().execute("INSERT INTO prefs (id, text, polarity, terms, created_at, active) "
                 "VALUES (?,?,?,?,?,1)",
                 (pid, text.strip()[:200], polarity,
                  json.dumps([t.strip().lower() for t in terms if t.strip()][:8]),
                  time.time()))
    db().commit()
    return {"id": pid, "text": text.strip()[:200], "polarity": polarity,
            "terms": terms, "active": 1}


def saturated_channels(threshold: int = 8) -> set:
    """Channels the user already has a lot of. A mood request should bring new sources,
    not mine these - with 50 clips from one channel already on disk, five more
    is not what 'something sad' means."""
    counts: dict[str, int] = {}
    for j in JOBS.values():
        if j.get("status") == "done" and j.get("channel_name"):
            counts[j["channel_name"]] = counts.get(j["channel_name"], 0) + 1
    return {ch for ch, n in counts.items() if n >= threshold}


def pref_anchors() -> tuple[list[str], list[str], list[str]]:
    """(negative_terms, positive_terms, avoid_lines) from the active preferences,
    for the ranker and the LLM. 'less reaction videos' -> reaction is a negative anchor and
    an avoid-line; 'more video essays' -> positive anchor."""
    neg, pos, avoid, want = [], [], [], []
    for p in load_prefs():
        terms = p["terms"] or [p["text"]]
        if p["polarity"] == "less":
            neg += terms
            avoid.append(p["text"])
        else:
            pos += terms
            want.append(p["text"])
    return neg, pos, avoid


def gather_taste() -> dict:
    """Channel weights and the liked/ignored lists that shape every pick.

    Extracted so the interactive suggester and the nightly auto-run read the
    same taste, instead of one of them quietly drifting from the other."""
    notes: list[str] = []
    # ------------------------------------------------------------------ weights
    # A channel's pull used to be `fetches + 1` per item, so EVERY download, opened
    # or not, raised its weight. The recommender's own output fed its own input:
    # the more it auto-picked a channel, the heavier that channel got, and the
    # hit rate fell below what the user picked by hand: a channel with 33 picks
    # and 4 opened outweighed one with 7 picks and 3 opened.
    #
    # Weight is now ENGAGEMENT, not volume. Per channel we track how many of its
    # items the user actually engaged with (opened, saved, rated up, or deliberately
    # added themselves) against how many were pushed at them, and weight by the
    # smoothed rate times the real engagement mass. A channel the user ignores sinks no
    # matter how much of it is on disk; a channel the user finishes rises on day one.
    have_vids: set[str] = set()
    loved, fetched_pos, disliked, ignored = [], [], [], []
    ch_name: dict[str, str] = {}
    cat_tot: dict[str, int] = {}    # per-category: how many the user has
    cat_eng: dict[str, int] = {}    # per-category: how many the user engaged with
    con: dict[str, float] = {}      # consumption: opens + likes (uncapped)
    adds: dict[str, int] = {}       # deliberate user-adds (saturated below)
    tot: dict[str, int] = {}        # times a channel was pushed / present
    down: dict[str, int] = {}       # explicit thumbs-down
    course = learn_course()
    for j in JOBS.values():
        if not j.get("video_id"):
            continue    # Twitch and live recordings are a side thing:
                        # they never shape taste, in either direction
        have_vids.add(j["video_id"])
        if is_learn(j, course):
            continue    # learning has its own taste (gather_learn_taste): a
                        # course the user works through must not pull tutorials
                        # into the fun picks
        fetches = j.get("delivered_count") or 0
        rating = j.get("rating") or 0
        user_add = j.get("source") != "auto"
        done_watch = bool(j.get("completed"))
        cid = j.get("channel_id") or ""
        if re.match(r"^UC[\w-]{22}$", cid):
            ch_name[cid] = j.get("channel_name") or ch_name.get(cid, "?")
            tot[cid] = tot.get(cid, 0) + 1
            if rating == -1:
                down[cid] = down.get(cid, 0) + 1
            else:
                # consumption is the real signal and is uncapped; FINISHING a clip
                # counts more than merely opening it (opening fires after ten
                # seconds, finishing means the user actually wanted it)
                c = (1.5 if done_watch else 1.0 if fetches else 0.0) + (1.0 if rating == 1 else 0.0)
                con[cid] = con.get(cid, 0.0) + c
                # a deliberate add is a weaker signal and SATURATES: adding a
                # 56-clip playlist is one decision, not 56, so it must not swamp
                # a channel the user actually finishes (see the cap below)
                if user_add and not fetches and rating != 1:
                    adds[cid] = adds.get(cid, 0) + 1
        cat = j.get("category")
        if cat:
            cat_tot[cat] = cat_tot.get(cat, 0) + 1
            if done_watch or rating == 1:
                cat_eng[cat] = cat_eng.get(cat, 0) + 1
            elif fetches:
                cat_eng[cat] = cat_eng.get(cat, 0) + 0.5   # opened, not finished
        entry = (j["title"], j.get("channel_name") or "?", fetches)
        if rating == 1:
            loved.append(entry)
        elif rating == -1:
            disliked.append(j["title"])
        elif j.get("source") == "auto" and not fetches:
            ignored.append(j["title"])
        elif j.get("status") in ("done", "evicted", "queued", "running"):
            fetched_pos.append(entry)
    fetched_pos.sort(key=lambda x: -x[2])

    import math as _math
    weights: dict[str, int] = {}
    eng: dict[str, float] = {}
    for cid in tot:
        # deliberate adds saturate: sqrt so 56 adds count ~3, not 56
        add_mass = 1.8 * _math.sqrt(adds.get(cid, 0)) if adds.get(cid) else 0.0
        mass = con.get(cid, 0.0) + min(add_mass, 3.5)
        eng[cid] = mass
        # add-one smoothing: 1 open out of 1 is not proof, it pulls toward the
        # unknown-rate of 0.5 until there is enough history to trust
        rate = (mass + 1.0) / (tot[cid] + 2.0)
        w = rate * (1.0 + mass) * 10.0
        if down.get(cid):
            w *= 0.25 ** down[cid]       # each thumbs-down quarters the channel
        weights[cid] = max(0, round(w))
    # anything with real engagement keeps at least a toehold, so a good channel
    # with a thin history is not rounded out of existence
    for cid, e in eng.items():
        if e >= 1.0 and weights.get(cid, 0) < 1:
            weights[cid] = 1
    # external likes (seen on YouTube, recorded here) weight their channel
    # and can introduce channels the library has never downloaded from
    for r in db().execute(
            "SELECT channel_id, COUNT(*) n FROM reco_seen "
            "WHERE outcome='liked' AND channel_id IS NOT NULL AND lane IS NULL "
            "AND video_id NOT IN (SELECT video_id FROM jobs "
            "                     WHERE video_id IS NOT NULL) "
            "GROUP BY channel_id"):
        if re.match(r"^UC[\w-]{22}$", r["channel_id"] or ""):
            weights[r["channel_id"]] = weights.get(r["channel_id"], 0) + 3 * r["n"]
    # likes whose rows were deleted still count: the ledger remembers
    loved += [(r["title"], r["channel"] or "?", 0) for r in db().execute(
        "SELECT title, channel FROM reco_seen WHERE outcome='liked' AND lane IS NULL "
        "AND video_id NOT IN (SELECT video_id FROM jobs "
        "                     WHERE video_id IS NOT NULL) "
        "ORDER BY suggested_at DESC LIMIT 10")]
    ignored = [r["title"] for r in db().execute(
        "SELECT title FROM reco_seen WHERE outcome='rejected' AND lane IS NULL "
        "ORDER BY suggested_at DESC LIMIT 10")] + ignored
    already_suggested = {r["video_id"] for r in
                         db().execute("SELECT video_id FROM reco_seen")}
    cat_rates = {c: (cat_eng.get(c, 0), cat_tot[c]) for c in cat_tot if cat_tot[c] >= 3}
    return {"weights": weights, "have_vids": have_vids, "loved": loved,
            "fetched_pos": fetched_pos, "disliked": disliked,
            "ignored": ignored, "already_suggested": already_suggested,
            "cat_rates": cat_rates, "notes": notes}


async def queue_auto(pick: dict, info: dict, slot: int, note: str,
                     lane: str | None = None) -> dict:
    """Create the job for one auto-pick, put it in the ledger as 'queued', and
    start it now or `slot` spacing gaps from now."""
    job = new_job(f"https://www.youtube.com/watch?v={pick['video_id']}", {"mode": "video"},
                  title=info.get("title") or pick["title"],
                  thumbnail=info.get("thumbnail"),
                  duration=info.get("duration"),
                  channel_id=info.get("channel_id") or pick.get("channel_id"),
                  channel_name=info.get("channel") or pick.get("channel"),
                  video_id=pick["video_id"], source="auto", note=note, lane=lane)
    db().execute(
        "INSERT OR REPLACE INTO reco_seen "
        "(video_id, title, channel, channel_id, suggested_at, outcome, lane) "
        "VALUES (?,?,?,?,?,?,?)",
        (pick["video_id"], pick["title"], pick.get("channel"),
         pick.get("channel_id"), time.time(), "queued", lane))
    db().commit()
    assert QUEUE
    # The slot is stamped on the job and persisted. It used to be an in-memory
    # sleep, so every restart re-spaced the whole backlog from zero and the tail
    # could never catch up: auto picks sat queued for months.
    delay = slot * RECO_SPACING_MIN * 60
    job["pace_at"] = time.time() + delay
    persist(job)
    if delay:
        job["stage"] = f"paced start in ~{delay // 60} min"
        asyncio.create_task(delayed_enqueue(job["id"], delay))
    else:
        QUEUE.put_nowait(job["id"])
    broadcast(job)
    return job


def record_offer(pick: dict, lane: str | None = None) -> None:
    """A ranked pick that was not auto-downloaded: a card the user can tap, no disk."""
    db().execute(
        "INSERT OR REPLACE INTO reco_seen "
        "(video_id, title, channel, channel_id, suggested_at, outcome, reason, duration, lane, topic) "
        "VALUES (?,?,?,?,?,?,?,?,?,?)",
        (pick["video_id"], pick.get("title"), pick.get("channel"), pick.get("channel_id"),
         time.time(), "offered", pick.get("reason") or pick.get("why"),
         pick.get("duration"), lane, pick.get("topic")))


# ------------------------------------------------------------ learn lane ---
LEARN_STATE: dict = {"running": False, "last": None}


def learn_slots(total: int) -> tuple[int, float]:
    """How many of tonight's `total` auto-downloads go to learning, and the
    credit that decided it. "1 in 3" of two picks a night cannot be met on any
    single night, so each run adds total/N to a running credit and spends whole
    units of it: 0, 1, 1, 0, 1, 1 ... is exactly one in three."""
    if not LEARN_ENABLED or total <= 0:
        return 0, 0.0
    credit = float(kv_get("learn_credit", 0.0) or 0.0) + total / max(1, LEARN_SHARE)
    return min(total, int(credit + 1e-9)), credit


def gather_learn_taste() -> dict:
    """The learn lane's own signals, read only from learning items: what the user
    finished or rated, what the user ignored, and the channels the user actually watches
    to learn (their new uploads become candidates)."""
    course = learn_course()
    done, parked, disliked, ignored = [], [], [], []
    chan: dict[str, float] = {}
    builds = {b["job_id"]: b for b in build_rows() if b["state"] != "pending"}
    # what the user built by hand, even from a video since deleted: the strongest signal
    built = [(b["source"] or "?", (JOBS.get(b["job_id"]) or {}).get("channel_name") or "?", b["what"])
             for b in builds.values() if b["state"] in ("blind", "proved")]
    for j in JOBS.values():
        if not j.get("video_id") or not is_learn(j, course):
            continue
        rating = j.get("rating") or 0
        opened = (j.get("delivered_count") or 0) > 0
        finished = bool(j.get("completed"))
        title = j.get("title") or ""
        b = builds.get(j["id"])
        if rating == -1:
            disliked.append(title)
            continue
        if b and b["state"] in ("blind", "proved"):
            pass                         # already in `built`
        elif b and b["parked"]:
            parked.append((title, j.get("channel_name") or "?"))
        elif rating == 1 or finished:
            done.append((title, j.get("channel_name") or "?"))
        elif (j.get("source") == "auto" and not opened and j.get("status") in ("done", "evicted")
              and time.time() - (j.get("finished_at") or 0) > 3 * 86400):
            ignored.append(title)        # last night's pick is not a miss yet
        cid = j.get("channel_id") or ""
        w = (1.5 if finished else 1.0 if opened else 0.0) + (1.0 if rating == 1 else 0.0)
        if b:
            # built from it beats watched it; a plan left to park is a weak maybe
            w = {"proved": 4.0, "blind": 3.0}.get(b["state"], 0.5 if b["parked"] else w)
        if w and re.match(r"^UC[\w-]{22}$", cid):
            chan[cid] = chan.get(cid, 0.0) + w
    # passed-on offers and deleted ignores: the ledger keeps them after the job is gone
    ignored += [r["title"] for r in db().execute(
        "SELECT title FROM reco_seen WHERE lane='learn' AND outcome='rejected' "
        "AND video_id NOT IN (SELECT video_id FROM jobs WHERE video_id IS NOT NULL) "
        "ORDER BY suggested_at DESC LIMIT 12") if r["title"]]
    return {"done": done + parked, "built": built, "disliked": disliked, "ignored": ignored,
            "channels": sorted(chan, key=lambda c: -chan[c])[:2],
            "have": {j["video_id"] for j in JOBS.values() if j.get("video_id")},
            "seen": {r["video_id"] for r in db().execute("SELECT video_id FROM reco_seen")}}


def avoided(text: str, avoid: list[str]) -> bool:
    """Whole-word match against the never-pick list, so "k8s" does not hit
    "k8sx" and "Neuro-sama" catches every clip title that names it."""
    return any(re.search(r"(?<!\w)" + re.escape(a) + r"(?!\w)", text or "", re.I)
               for a in avoid if a)


async def learn_lane(trigger: str, auto_n: int, budget: int, dry: bool = False,
                     slot0: int = 0) -> dict:
    """Find videos to learn from. Search the topics (the model words the
    queries the way builders title their videos), add new uploads from the
    learning channels the user actually watches, rank for teaching value, then
    auto-download `auto_n` of them inside `budget` bytes and offer the next
    best on the Learn tab. `slot0` is where its downloads join the pacing."""
    s: dict = {"trigger": trigger, "started_at": time.time(), "dry": dry, "picked": [],
               "offered": 0, "notes": [], "candidates": 0, "queued": 0, "bytes": 0}
    LEARN_STATE["running"] = True
    try:
        t = gather_learn_taste()
        topics = list(LEARN_TOPICS)
        if not topics and not t["done"] and not t["built"]:
            s["notes"].append("no topics yet")
            return s
        # each run leads with the next topic, so a long list is not decided by its first line
        rot = int(kv_get("learn_rot", 0) or 0)
        if topics:
            k = rot % len(topics)
            topics = topics[k:] + topics[:k]
        if not dry:
            kv_set("learn_rot", rot + 1)
        profile = reco.build_learn_profile(topics, LEARN_STYLE, LEARN_AVOID,
                                           t["done"], t["disliked"], t["ignored"], t["built"])
        llm_ok = True
        try:
            await asyncio.to_thread(reco.llm_warmup, LLM_BASE_URL, LLM_MODEL)
        except Exception as exc:
            llm_ok = False
            s["notes"].append(f"llm unavailable: {type(exc).__name__}")
        queries: list[str] = []
        for attempt in range(2 if llm_ok else 0):
            # one retry: local servers sometimes answer a lone 400 and the
            # same call then works, each in about a second
            try:
                queries = await asyncio.to_thread(
                    reco.invent_learn_queries, LLM_BASE_URL, LLM_MODEL, profile,
                    min(3, len(topics)) if topics else 3)
                break
            except Exception as exc:
                if attempt:
                    s["notes"].append(f"query llm: {str(exc)[:70]}")
                else:
                    await asyncio.sleep(5)
        if not queries:
            queries = topics[:3]           # a topic line still searches well on its own
        s["queries"] = queries

        cands: list[dict] = []
        for qi, q in enumerate(queries):
            # query i was asked for topic i (and the fallback IS topic i), so
            # the card can say which topic it serves instead of "search: ..."
            topic = topics[qi] if qi < len(topics) else None
            try:
                info = await run_ytdlp_json(["--flat-playlist", f"ytsearch10:{q}"])
            except HTTPException:
                s["notes"].append(f"search failed: {q[:30]}")
                continue
            for e in info.get("entries") or []:
                if e and e.get("id"):
                    cands.append({"video_id": e["id"], "title": e.get("title") or "",
                                  "channel": e.get("channel") or e.get("uploader") or "?",
                                  "channel_id": e.get("channel_id"),
                                  "duration": e.get("duration"), "why": f"search: {q}",
                                  "topic": topic})
        for cid in t["channels"]:
            try:
                cands.extend(await channel_uploads(cid))
            except HTTPException as exc:
                s["notes"].append(f"channel fetch: {str(exc.detail)[:50]}")

        pool: dict[str, dict] = {}
        kept_out = 0
        for c in cands:
            vid = c["video_id"]
            if vid in t["have"] or vid in t["seen"] or vid in pool:
                continue
            if c.get("duration") is not None and c["duration"] < RECO_MIN_SECONDS:
                continue
            if avoided(c["title"], LEARN_AVOID) or avoided(c.get("channel"), LEARN_AVOID):
                kept_out += 1
                continue
            pool[vid] = c
        if kept_out:
            s["notes"].append(f"kept out {kept_out} on the never-pick list")
        cand = list(pool.values())
        s["candidates"] = len(cand)
        if not cand:
            s["notes"].append("nothing new to consider")
            return s
        if len(cand) > 24:
            try:
                pos = [x[0] for x in t["built"]] + [x[0] for x in t["done"][:30]] + LEARN_STYLE
                neg = t["disliked"] + t["ignored"] + LEARN_AVOID
                cand = await asyncio.to_thread(reco.embed_rerank, EMBED_URL, cand, pos, neg,
                                               "; ".join(topics), 24)
                s["notes"].append(f"embed-narrowed {s['candidates']}->{len(cand)}")
            except Exception as exc:
                s["notes"].append(f"embed: {str(exc)[:50]}")
                cand = cand[:40]

        want_n = auto_n + 8
        try:
            if not llm_ok:
                raise RuntimeError("llm down")
            picks = await asyncio.to_thread(reco.rank_learn, LLM_BASE_URL, LLM_MODEL,
                                            profile, cand, want_n, topics)
            picks = diversify(picks, len(picks))
            s["ranker"] = "llm"
        except Exception as exc:
            # unranked search order is a guess, not worth disk: offer it, the user chooses
            s["notes"].append(f"rank llm: {str(exc)[:70]}, offers only")
            s["ranker"] = "fallback"
            picks = [{**c, "reason": ""} for c in cand[:want_n]]   # the topic label says enough
            auto_n = 0

        taken: set[str] = set()
        for pick in picks:
            if s["queued"] >= auto_n or budget <= 0:
                break
            if s["queued"]:
                await asyncio.sleep(3)          # probe politely, never in a burst
            try:
                info = await run_ytdlp_json([f"https://www.youtube.com/watch?v={pick['video_id']}"])
            except HTTPException:
                s["notes"].append(f"probe failed: {pick['title'][:40]}")
                continue
            if (info.get("duration") or RECO_MIN_SECONDS) < RECO_MIN_SECONDS:
                s["notes"].append(f"too short: {pick['title'][:40]}")
                taken.add(pick["video_id"])
                continue
            est = info.get("filesize_approx") or 0
            if est > budget:
                s["notes"].append(f"over budget: {pick['title'][:40]}")
                continue
            # no "old video" bar here: a good build video from 2019 still teaches
            note = pick.get("reason") or pick.get("why")
            taken.add(pick["video_id"])
            s["queued"] += 1
            s["picked"].append({"title": info.get("title") or pick["title"], "reason": note})
            if dry:
                continue
            budget -= est
            s["bytes"] += est
            await queue_auto(pick, info, slot0 + s["queued"] - 1, note, lane="learn")
        if not dry:
            for pick in picks:
                if s["offered"] >= 8:
                    break
                if pick["video_id"] not in taken:
                    record_offer(pick, "learn")
                    s["offered"] += 1
            db().commit()
        return s
    except Exception as exc:
        s["notes"].append(f"crashed: {type(exc).__name__}: {exc}")
        return s
    finally:
        s["finished_at"] = time.time()
        LEARN_STATE["last"] = s
        LEARN_STATE["running"] = False


async def recommender_run(trigger: str, dry: bool = False, want: str = "") -> dict:
    """Gather candidates, rank them, queue the best few under a budget."""
    while LEARN_STATE["running"]:            # a "Find more" from the Learn tab
        await asyncio.sleep(5)
    if RECO_STATE["running"]:
        return {"error": "already running"}
    RECO_STATE["running"] = True
    summary: dict = {"trigger": trigger, "started_at": time.time(), "dry": dry,
                     "want": want, "picked": [], "notes": [], "candidates": 0}
    stale = expire_stale_suggestions()
    if stale:
        summary["notes"].append(f"{stale} stale unopened picks marked rejected")
    try:
        free = free_gb()
        if free < MIN_FREE_GB + 2:
            summary["notes"].append(f"skipped: only {free:.1f} GB free")
            return summary

        # The learn lane goes first. Its share is the smaller one, so it gets
        # first claim on tonight's slots and budget, and any slot it cannot
        # fill goes back to the fun picks below.
        budget = int(RECO_MAX_GB_PER_RUN * 1024**3)
        learn_got = 0
        if LEARN_ENABLED and not want:
            n_learn, credit = learn_slots(RECO_AUTO_PICKS)
            ls = await learn_lane(trigger, n_learn, budget, dry)
            learn_got = ls["queued"]
            budget -= ls["bytes"]
            summary["learn"] = {k: ls.get(k) for k in
                                ("queued", "offered", "candidates", "picked", "notes")}
            if not dry and RECO_AUTO_PICKS > 0:
                # an unfilled slot carries over, but only one: a lane that
                # found nothing for a week must not take a whole night after
                kv_set("learn_credit", max(0.0, min(credit - learn_got, 1.0)))

        t = gather_taste()
        weights = t["weights"]; have_vids = t["have_vids"]
        loved = t["loved"]; fetched_pos = t["fetched_pos"]
        disliked = t["disliked"]; ignored = t["ignored"]
        already_suggested = t["already_suggested"]
        summary["notes"] += t["notes"]
        if not weights:
            summary["notes"].append("no channel history yet")
            return summary

        # candidates: channel uploads via yt-dlp, then LLM-invented searches
        cands: list[dict] = []
        fetch_sem = asyncio.Semaphore(3)

        async def _one_channel(cid: str) -> list[dict]:
            async with fetch_sem:
                return await channel_uploads(cid)

        feeds = await asyncio.gather(*[_one_channel(c) for c in weights],
                                     return_exceptions=True)
        for f in feeds:
            if isinstance(f, Exception):
                detail = getattr(f, "detail", None) or type(f).__name__
                summary["notes"].append(f"channel fetch: {str(detail)[:50]}")
            else:
                cands.extend(f)

        profile = reco.build_profile(loved, fetched_pos, disliked, ignored, t.get("cat_rates"))
        llm_ok = True
        try:
            await asyncio.to_thread(reco.llm_warmup, LLM_BASE_URL, LLM_MODEL)
        except Exception as exc:
            llm_ok = False
            summary["notes"].append(f"llm unavailable: {type(exc).__name__}")
        try:
            if not llm_ok:
                raise RuntimeError("llm down")
            queries = await asyncio.to_thread(
                reco.invent_queries, LLM_BASE_URL, LLM_MODEL, profile, want)
            summary["queries"] = queries
        except Exception as exc:
            queries = []
            summary["notes"].append(f"query llm: {str(exc)[:70]}")
        for qi, q in enumerate(queries):
            try:
                prefix = "ytsearchdate8" if qi == 0 else "ytsearch8"
                info = await run_ytdlp_json(["--flat-playlist", f"{prefix}:{q}"])
                for e in info.get("entries") or []:
                    if e and e.get("id"):
                        cands.append({
                            "video_id": e["id"],
                            "title": e.get("title") or "",
                            "channel": e.get("channel") or e.get("uploader") or "?",
                            "channel_id": e.get("channel_id"),
                            "duration": e.get("duration"),
                            "why": f"search: {q}"})
            except HTTPException:
                summary["notes"].append(f"search failed: {q[:30]}")

        uniq: dict[str, dict] = {}
        for c in cands:
            if c["video_id"] not in have_vids and c["video_id"] not in already_suggested:
                uniq.setdefault(c["video_id"], c)
        candidates = list(uniq.values())
        # Shorts and clips are not library material; unknown durations pass
        # here and are checked again at the probe, which always knows
        longform = [c for c in candidates
                    if c.get("duration") is None or c["duration"] >= RECO_MIN_SECONDS]
        if len(longform) < len(candidates):
            summary["notes"].append(
                f"filtered {len(candidates) - len(longform)} under "
                f"{RECO_MIN_SECONDS // 60} min")
        candidates = longform
        summary["candidates"] = len(candidates)
        if not candidates:
            summary["notes"].append("nothing new to consider")
            return summary

        # stage one: embedding similarity narrows the candidate pool to what
        # resembles things the user finishes (minus what the user rejects) before the LLM
        # ever sees it. On the nightly run there is no request, so it leans on
        # the positive centroid. Degrades to the raw pool if embed is down.
        pref_neg, pref_pos, pref_avoid = pref_anchors()
        pool = candidates
        if len(candidates) > 30:
            try:
                pos = [x[0] for x in t.get("fetched_pos", [])[:30]] + \
                      [x[0] for x in t.get("loved", [])[:20]] + pref_pos
                neg = list(t.get("disliked", [])) + list(t.get("ignored", [])) + pref_neg
                pool = await asyncio.to_thread(
                    reco.embed_rerank, EMBED_URL, candidates, pos, neg, "", 30)
                summary["notes"].append(f"embed-narrowed {len(candidates)}->{len(pool)}")
            except Exception as exc:
                summary["notes"].append(f"embed: {str(exc)[:50]}")
                pool = candidates[:80]
        try:
            if not llm_ok:
                raise RuntimeError("llm down")
            ranked = await asyncio.to_thread(
                reco.rank, LLM_BASE_URL, LLM_MODEL, profile,
                pool, min(RECO_MAX_ITEMS_PER_RUN * 2, 16), "", pref_avoid)
            picks = diversify(ranked, len(ranked))   # full order; gate skips backfill
            summary["ranker"] = "llm"
        except Exception as exc:
            summary["notes"].append(f"rank llm: {str(exc)[:70]}, recency fallback")
            summary["ranker"] = "fallback"
            # round-robin channels by weight so one prolific channel does
            # not fill every slot
            by_chan: dict[str, list] = {}
            for c in candidates:
                if c.get("channel_id") in weights:
                    by_chan.setdefault(c["channel_id"], []).append(c)
            for lst in by_chan.values():
                lst.sort(key=lambda c: c.get("pos", 999))
            order = sorted(by_chan, key=lambda cid: -weights.get(cid, 0))
            picks = []
            while len(picks) < RECO_MAX_ITEMS_PER_RUN * 2 and any(by_chan.values()):
                for cid in order:
                    if by_chan[cid] and len(picks) < RECO_MAX_ITEMS_PER_RUN * 2:
                        c = by_chan[cid].pop(0)
                        picks.append({**c, "reason": c["why"]})

        queued_n = 0
        fun_slots = RECO_AUTO_PICKS - learn_got
        offered_ids: set[str] = set()
        for pick in picks:
            # Auto-download only the few it is surest about; the rest become cards
            # the user can tap. Fetching 8 things the user opens 21% of wasted disk and turned
            # every ignore into a silent 'queued' row; offering instead makes an
            # ignore an instant free negative and downloads nothing the user did not pick.
            if queued_n >= fun_slots or budget <= 0:
                break
            if queued_n:
                await asyncio.sleep(3)          # probe politely, never in a burst
            url = f"https://www.youtube.com/watch?v={pick['video_id']}"
            try:
                info = await run_ytdlp_json([url])
            except HTTPException:
                summary["notes"].append(f"probe failed: {pick['title'][:40]}")
                continue
            age_days = None
            up = info.get("upload_date")
            if up:
                try:
                    age_days = int((time.time()
                                    - time.mktime(time.strptime(up, "%Y%m%d"))) // 86400)
                except ValueError:
                    pass
            # their rule, enforced with real dates: old needs to be a sure hit
            if (age_days is not None and age_days > RECO_OLD_DAYS
                    and pick.get("confidence") != "high"):
                summary["notes"].append(
                    f"passed on old ({age_days}d, no high confidence): {pick['title'][:36]}")
                continue
            if (info.get("duration") or RECO_MIN_SECONDS) < RECO_MIN_SECONDS:
                summary["notes"].append(f"too short: {pick['title'][:40]}")
                continue
            est = info.get("filesize_approx") or 0
            if est > budget:
                summary["notes"].append(f"over budget: {pick['title'][:40]}")
                continue
            entry = {"title": info.get("title") or pick["title"],
                     "reason": pick.get("reason") or pick.get("why"),
                     "age_days": age_days,
                     "confidence": pick.get("confidence") or "normal"}
            queued_n += 1
            summary["picked"].append(entry)
            # Never offer what was just queued. The offer pass below used to
            # rewrite every auto-download's ledger row from 'queued' to
            # 'offered', so an ignored auto-pick never
            # expired into the 'rejected' signal expire_stale_suggestions makes.
            offered_ids.add(pick["video_id"])
            if dry:
                continue
            budget -= est
            await queue_auto(pick, info, learn_got + queued_n - 1, entry["reason"])

        # everything ranked but not auto-downloaded becomes an OFFER: a card the user
        # can tap, no probe, no disk. Uses the flat metadata already in hand.
        if not dry:
            offer_n = 0
            for pick in picks:
                vid = pick.get("video_id")
                if not vid or vid in offered_ids:
                    continue
                if vid in have_vids or vid in already_suggested:
                    continue
                if offer_n >= 12:
                    break
                record_offer(pick)
                offered_ids.add(vid)
                offer_n += 1
            if offer_n:
                db().commit()
                summary["offered"] = offer_n
        return summary
    except Exception as exc:
        summary["notes"].append(f"crashed: {type(exc).__name__}: {exc}")
        return summary
    finally:
        summary["finished_at"] = time.time()
        RECO_STATE["last"] = summary
        RECO_STATE["running"] = False


def next_reco_run(after: float) -> float:
    """The first RECO_TIME in RECO_TZ strictly after `after` (epoch seconds)."""
    try:
        tz = zoneinfo.ZoneInfo(RECO_TZ)
    except Exception:
        tz = zoneinfo.ZoneInfo("UTC")
    hh, mm = (int(x) for x in RECO_TIME.split(":"))
    day = datetime.fromtimestamp(after, tz).date()
    for _ in range(3):
        slot = datetime(day.year, day.month, day.day, hh, mm, tzinfo=tz).timestamp()
        if slot > after:
            return slot
        day += timedelta(days=1)
    return after + 86400


async def reco_scheduler() -> None:
    """Fire the recommender once a night at the owner's local time. It used to
    sleep straight to the target, up to 24 h, so a time changed on the Settings
    page was ignored until the old one passed. Now it looks again every 30 s; a
    slot up to 90 s old still counts as due, so a slice can never step over it."""
    fired_for = None
    while True:
        now = time.time()
        due = next_reco_run(now - 90)
        if due <= now and due != fired_for:
            fired_for = due
            RECO_STATE["next"] = next_reco_run(now)
            if RECO_ENABLED:
                try:
                    await recommender_run("nightly")
                except Exception as exc:
                    print(f"[reco] nightly run failed: {exc}", flush=True)
            continue
        upcoming = due if due > now else next_reco_run(now)
        RECO_STATE["next"] = upcoming
        await asyncio.sleep(min(30, max(1, upcoming - now)))


AUTO_UPDATE = _env("YTDL_AUTO_UPDATE", True, bool)


async def ytdlp_updater() -> None:
    """YouTube changes often and an old yt-dlp is the usual reason downloads
    start failing. The container updates it at start; this keeps a long
    running one current. yt-dlp checks the release signature itself."""
    while True:
        await asyncio.sleep(24 * 3600)
        if not AUTO_UPDATE:
            continue
        while PROCS:                     # never swap the binary mid-download
            await asyncio.sleep(300)
        try:
            proc = await asyncio.create_subprocess_exec(
                YTDLP, "-U", stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=300)
            last = (out or b"").decode(errors="replace").strip().splitlines()[-1:]
            print(f"[yt-dlp] update: {last[0] if last else proc.returncode}", flush=True)
        except Exception as exc:
            print(f"[yt-dlp] update failed: {exc}", flush=True)


async def sweeper() -> None:
    """Keep the library inside its age limit and its size cap."""
    while True:
        await asyncio.sleep(1800)
        try:
            enforce_library()
        except Exception as exc:
            print(f"[sweeper] library enforcement failed: "
                  f"{type(exc).__name__}: {exc}", flush=True)


# ---------------------------------------------------------------- app -----
async def lifespan(app: FastAPI):
    global QUEUE
    TEMP_DIR.mkdir(parents=True, exist_ok=True)
    db()
    load_settings()           # before anything reads a setting, workers included
    load_jobs()
    sweep_orphans()
    QUEUE = asyncio.Queue()
    # re-feed queued jobs after a restart: user jobs immediately, auto picks
    # re-spaced, so a restart never turns a paced batch into a burst
    now = time.time()
    due = paced = fresh = 0
    unpaced = []
    for job in sorted([j for j in JOBS.values() if j["status"] == "queued"],
                      key=lambda j: j["created_at"]):
        if job.get("source") != "auto":
            QUEUE.put_nowait(job["id"])       # their own links always go first
            due += 1
            continue
        at = job.get("pace_at")
        if at and at > now:                   # a slot still in the future
            job["stage"] = f"paced start in ~{int((at - now) // 60)} min"
            asyncio.create_task(delayed_enqueue(job["id"], at - now))
            paced += 1
        elif at:                              # slot already due: resume it
            QUEUE.put_nowait(job["id"])
            due += 1
        else:                                 # never paced (older build)
            unpaced.append(job)
    for k, job in enumerate(unpaced):         # pace that tail once, from now
        gap = k * RECO_SPACING_MIN * 60
        job["pace_at"] = now + gap
        persist(job)
        if gap:
            job["stage"] = f"paced start in ~{gap // 60} min"
            asyncio.create_task(delayed_enqueue(job["id"], gap))
            fresh += 1
        else:
            QUEUE.put_nowait(job["id"])
            due += 1
    print(f"[queue] resume: {due} due now, {paced} on their old slots, "
          f"{fresh} newly paced", flush=True)
    resize_workers()
    ytdlp_version()           # warm the Settings health line
    tasks = [asyncio.create_task(sweeper())]
    tasks.append(asyncio.create_task(backup_loop()))
    tasks.append(asyncio.create_task(reco_scheduler()))
    tasks.append(asyncio.create_task(thumb_backfill()))
    tasks.append(asyncio.create_task(embed_worker()))
    tasks.append(asyncio.create_task(preburn_worker()))
    tasks.append(asyncio.create_task(ytdlp_updater()))
    if not admin_exists():
        setup_code()          # first run: put the code in the log right away
    yield
    # a restart used to leave yt-dlp and ffmpeg running detached, still writing
    for jid, proc in list(PROCS.items()):
        kill_tree(proc)
        job = JOBS.get(jid)
        if job and job["status"] in ("running", "processing"):
            job.update(status="error", stage="", speed=None, eta=None,
                       error="interrupted by server shutdown")
            persist(job)
    for _ in range(20):
        if all(p.returncode is not None for p in PROCS.values()):
            break
        await asyncio.sleep(0.25)
    for proc in list(PROCS.values()):
        kill_tree(proc, signal.SIGKILL)
    for t in tasks + list(WORKERS.values()):
        t.cancel()


app = FastAPI(title="Larder", lifespan=lifespan, docs_url=None, redoc_url=None,
              openapi_url=None)


if ALLOWED_HOSTS != ["*"]:
    from starlette.middleware.trustedhost import TrustedHostMiddleware
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=ALLOWED_HOSTS)


AUTH_OPEN = {"/api/auth/me", "/api/auth/login", "/api/auth/setup", "/api/health/live"}
ADMIN_READS = ("/api/settings", "/api/health", "/api/admin/")


def same_origin(request: Request) -> bool:
    """Browsers say where a request came from. A page on another port of this
    host (another service on the same host, say) is "same-site", and SameSite cookies
    ride along on same-site requests, so the cookie alone does not stop it."""
    site = request.headers.get("sec-fetch-site")
    if site:
        return site in ("same-origin", "none")
    origin = request.headers.get("origin")
    if not origin:
        return True                      # not a browser: curl, scripts
    return urlparse(origin).netloc in {request.headers.get("host"),
                                       request.headers.get("x-forwarded-host")}


@app.middleware("http")
async def require_admin(request: Request, call_next):
    path, writes = request.url.path, request.method not in ("GET", "HEAD", "OPTIONS")
    if path.startswith("/api/") and (writes or AUTH_READS or path.startswith(ADMIN_READS)):
        if writes and not same_origin(request):
            return JSONResponse({"detail": "cross-site request refused"}, 403)
        if path not in AUTH_OPEN and not signed_in(request):
            return JSONResponse({"detail": "Sign in to do that.",
                                 "auth": "login" if admin_exists() else "setup"}, 401)
    return await call_next(request)


@app.middleware("http")
async def restrict_source(request: Request, call_next):
    host = request.client.host if request.client else ""
    try:
        ip = ipaddress.ip_address(host)
        allowed = any(ip in net for net in _NETS)
    except ValueError:
        allowed = False
    if not allowed:
        return JSONResponse({"detail": f"{host} is not on the allowed network"}, 403)
    return await call_next(request)


def asset_version() -> str:
    """Stamp the asset urls so an edited app.js can never be paired with a
    newer index.html. Without this the browser keeps a stale script that
    reaches for elements the new page no longer has, and dies silently."""
    h = hashlib.md5()
    for name in ("app.js", "style.css", "settings.js", "settings.css", "auth.js"):
        f = STATIC / name
        if f.exists():
            h.update(str(f.stat().st_mtime_ns).encode())
    return h.hexdigest()[:10]


@app.get("/manifest.json")
async def manifest():
    return JSONResponse({
        "name": "Larder", "short_name": "Larder", "start_url": "/", "scope": "/",
        "description": "Your self-hosted video pantry.",
        "display": "standalone", "background_color": "#0a0b09", "theme_color": "#0a0b09",
        "icons": [{"src": "/static/icon-192.png", "sizes": "192x192", "type": "image/png"},
                  {"src": "/static/icon-512.png", "sizes": "512x512", "type": "image/png"},
                  {"src": "/static/icon-maskable-512.png", "sizes": "512x512",
                   "type": "image/png", "purpose": "maskable"}],
    }, headers={"Cache-Control": "no-cache"})


@app.get("/sw.js")
async def service_worker():
    """Served from the root so its scope covers the whole app; the static mount
    would pin it to /static/. no-cache so a new worker is picked up on reload."""
    return FileResponse(STATIC / "sw.js", media_type="application/javascript",
                        headers={"Service-Worker-Allowed": "/", "Cache-Control": "no-cache"})


@app.get("/")
async def index():
    version = asset_version()
    html = (STATIC / "index.html").read_text(encoding="utf-8")
    html = html.replace("/static/app.js", f"/static/app.js?v={version}")
    html = html.replace("/static/style.css", f"/static/style.css?v={version}")
    html = html.replace("/static/auth.js", f"/static/auth.js?v={version}")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


_classify_task: "asyncio.Task | None" = None


def schedule_classify() -> None:
    """Tag untagged items a few seconds after the last download settles.

    Debounced on purpose: a 38-item playlist finishing would otherwise fire 38
    LLM sweeps. One timer, reset on each new arrival, so the whole batch is
    classified in a couple of calls once the dust settles."""
    global _classify_task
    if not (LLM_BASE_URL and LLM_MODEL):
        return                           # no model set up: nothing to tag with
    if _classify_task and not _classify_task.done():
        _classify_task.cancel()

    async def _run():
        try:
            await asyncio.sleep(20)
            while True:
                did = await classify_batch(30)
                if did < 30:
                    break          # caught up
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            print(f"[classify] auto sweep failed: {exc}", flush=True)

    try:
        _classify_task = asyncio.create_task(_run())
    except RuntimeError:
        pass                        # no loop yet (startup); the nightly run covers it


async def classify_batch(limit: int = 24) -> int:
    """Tag up to `limit` unclassified library items. Returns how many landed.

    Batched because the model answers a 18-item prompt in ~6s but a one-at-a-time
    loop would pay the request overhead 185 times.
    """
    rows = db().execute(
        "SELECT id, title, channel_name FROM jobs "
        "WHERE (category IS NULL OR (category='music' AND music_tag IS NULL)) "
        "AND status='done' AND title IS NOT NULL "
        "ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
    if not rows:
        return 0
    items = [dict(r) for r in rows]
    try:
        await asyncio.to_thread(reco.llm_warmup, LLM_BASE_URL, LLM_MODEL)
        res = await asyncio.to_thread(reco.classify, LLM_BASE_URL, LLM_MODEL, items)
    except Exception as exc:                       # model down, bad JSON, timeout
        print(f"[classify] failed: {exc}", flush=True)
        return 0
    n = 0
    for jid, v in res.items():
        # a music item re-swept only for its tag keeps its category if the model
        # flips it to something else: the tag pass must never un-music a track
        prev = db().execute("SELECT category FROM jobs WHERE id=?", (jid,)).fetchone()
        cat = v["category"]
        if prev and prev["category"] == "music" and cat != "music":
            cat = "music"
        mt = v.get("music_tag") if cat == "music" else None
        if cat == "music" and not mt:
            mt = "other"
        db().execute("UPDATE jobs SET category=?, listenable=?, music_tag=? WHERE id=?",
                     (cat, v["listenable"], mt, jid))
        j = JOBS.get(jid)
        if j:
            j["category"], j["listenable"], j["music_tag"] = cat, v["listenable"], mt
            broadcast(j)          # else the UI shows stale tags until a reconnect
        n += 1
    db().commit()
    return n


@app.post("/api/classify/run")
async def classify_run(payload: dict | None = None):
    limit = int((payload or {}).get("limit") or 24)
    done = await classify_batch(max(1, min(limit, 60)))
    left = db().execute(
        "SELECT COUNT(*) AS c FROM jobs WHERE category IS NULL AND status='done'"
    ).fetchone()["c"]
    return {"classified": done, "remaining": left}


@app.post("/api/jobs/{jid}/category")
async def set_category(jid: str, payload: dict):
    """Manual override. The model is a first pass, not the authority."""
    cat = str(payload.get("category") or "").lower().strip()
    if cat not in reco.CATEGORIES:
        raise HTTPException(400, f"category must be one of {reco.CATEGORIES}")
    listen = payload.get("listenable")
    row = db().execute("SELECT id FROM jobs WHERE id=?", (jid,)).fetchone()
    if not row:
        raise HTTPException(404, "no such job")
    if listen is None:
        db().execute("UPDATE jobs SET category=? WHERE id=?", (cat, jid))
    else:
        db().execute("UPDATE jobs SET category=?, listenable=? WHERE id=?",
                     (cat, 1 if listen else 0, jid))
    db().commit()
    j = JOBS.get(jid)
    if j:
        j["category"] = cat
        if listen is not None:
            j["listenable"] = 1 if listen else 0
        broadcast(j)
    return {"ok": True, "category": cat}


@app.get("/api/series")
async def series_index():
    """Every multi-part show in the library, and which parts are missing.

    Written because a 38-item playlist of one show landed as loose
    clips, so the library looked full while the show was unwatchable in order."""
    rows = db().execute(
        "SELECT series, part_no, part_total, channel_name, channel_id, "
        "       COUNT(*) AS clips, SUM(COALESCE(filesize,0)) AS bytes "
        "FROM jobs WHERE series IS NOT NULL AND status='done' "
        "GROUP BY series, part_no ORDER BY series, part_no").fetchall()
    by: dict[str, dict] = {}
    for r in rows:
        e = by.setdefault(r["series"], {
            "series": r["series"], "channel_name": r["channel_name"],
            "channel_id": r["channel_id"], "parts": {}, "clips": 0,
            "bytes": 0, "total": None, "loose": 0})
        if r["part_no"] is None:
            e["loose"] += r["clips"]       # in the show, but with no part number
        else:
            e["parts"][str(r["part_no"])] = r["clips"]
            if r["part_total"]:
                e["total"] = max(e["total"] or 0, r["part_total"])
        e["clips"] += r["clips"]
        e["bytes"] += r["bytes"] or 0
    out = []
    for e in by.values():
        # e["parts"] is keyed by STRING for the JSON response; compare against ints
        # or every part reads as missing (it did, on first run: "have [1,2,3,5...]
        # MISSING 1..14" in the same row).
        have = sorted(int(k) for k in e["parts"])
        have_set = set(have)
        e["have"] = have
        # With "Part 9 of 14" the real total is known, so a gap at the END counts
        # too. Without it, only gaps BELOW the highest part owned are knowable:
        # there may always be a later part that does not exist yet.
        top = e["total"] or (max(have) if have else 0)
        e["missing"] = [p for p in range(1, top + 1) if p not in have_set]
        e["complete"] = not e["missing"]
        out.append(e)
    # a "show" of one item is just a clip whose name happened to repeat once
    out = [e for e in out if e["clips"] >= 2]
    out.sort(key=lambda e: (e["complete"], -e["clips"]))
    return {"series": out}


@app.post("/api/series/missing")
async def series_missing(request: Request):
    """Find each missing part of a show on YouTube and return ONE verified match per
    part. Downloads nothing.

    A plain search for "The Special part 4" happily returns part 3, part 5 or a
    reaction video. So a candidate only counts if its OWN title parses, through the
    same segment parser that grouped the library, to this show AND this part
    number, and if it is long-form. Same channel wins ties."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    name = str(body.get("series") or "").strip()
    channel = str(body.get("channel") or "").strip()
    parts = [int(x) for x in (body.get("parts") or []) if str(x).isdigit()][:20]
    if not name or not parts:
        raise HTTPException(400, "need series and parts")
    want_name = re.sub(r"[^a-z0-9]+", " ", name.lower()).strip()
    # Only things that worked count as owned. Parts 10 and 14 of their playlist were
    # in JOBS with status=error, so "already have it" silently skipped them and the
    # search reported "no confident match" for videos that plainly exist.
    have = {j.get("video_id") for j in JOBS.values()
            if j.get("video_id") and j.get("status") in ("done", "queued", "running")}
    failed = {j.get("video_id"): j for j in JOBS.values()
              if j.get("video_id") and j.get("status") in ("error", "cancelled", "evicted")}
    totals = [j.get("part_total") for j in JOBS.values()
              if j.get("series") == name and j.get("part_total")]
    show_total = max(totals) if totals else None

    async def one(part: int) -> dict:
        # "of 14" in the query is load-bearing. Without it YouTube floods the
        # results with a 20-clip "Special Part 4", every one of which the
        # matcher (correctly) rejects, leaving nothing for parts that DO exist.
        # With the total, the missing parts come straight back.
        qs = []
        if show_total:
            qs.append(f"{channel} {name} Part {part} of {show_total}".strip())
        qs.append(f"{channel} {name} part {part}".strip())
        entries: list[dict] = []
        for q in qs:
            try:
                info = await run_ytdlp_json(["--flat-playlist", f"ytsearch10:{q}"])
                entries += [e for e in (info.get("entries") or []) if e]
            except HTTPException:
                continue
        if not entries:
            return {"part": part, "error": "search failed"}
        best = None
        for e in entries:
            if not e or not e.get("id") or e["id"] in have:
                continue
            title = e.get("title") or ""
            hit = False
            for seg in _segments(title):
                base, n, tot = _parse_segment(seg)
                b = re.sub(r"[^a-z0-9]+", " ", base.lower()).strip()
                # the show name must match and the part number must be THIS part
                if n != part or not (want_name in b or b in want_name):
                    continue
                # ...and in the same numbering scheme. When the show is "of 14", a
                # bare "The Special Part 4" is the FOURTH SPECIAL, not clip 4, and
                # the first version of this returned "Part 6 of 20 | The Special
                # Part 4" as the missing clip 4.
                if show_total and tot != show_total:
                    continue
                hit = True
                break
            if not hit:
                continue
            dur = e.get("duration")
            if dur is not None and dur < RECO_MIN_SECONDS:
                continue
            ch = e.get("channel") or e.get("uploader") or ""
            score = (2 if channel and ch.lower() == channel.lower() else 0) + (dur or 0) / 1e6
            if best is None or score > best[0]:
                best = (score, e, ch)
        if not best:
            return {"part": part, "error": "no confident match"}
        _, e, ch = best
        vid = e["id"]
        old = failed.get(vid)
        return {"part": part, "video_id": vid,
                # a failed earlier attempt: requeue that job instead of making a twin
                "retry_job": old["id"] if old else None,
                "retry_reason": (old.get("error") or old.get("status")) if old else None,
                "url": f"https://www.youtube.com/watch?v={vid}",
                "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
                "title": e.get("title") or "", "channel": ch,
                "duration": e.get("duration")}

    results = await asyncio.gather(*[one(p) for p in parts])
    return {"series": name, "items": sorted(results, key=lambda r: r["part"])}


def show_order(name: str) -> list[dict]:
    """The same order the UI plays: numbered parts first, then the rest by title."""
    items = [j for j in JOBS.values()
             if j.get("series") == name and j.get("status") == "done" and j.get("filename")]
    num = sorted([j for j in items if j.get("part_no") is not None],
                 key=lambda j: (j["part_no"], j.get("title") or ""))
    rest = sorted([j for j in items if j.get("part_no") is None],
                  key=lambda j: j.get("title") or "")
    return num + rest


@app.get("/api/series/zip")
async def series_zip(name: str, request: Request):
    """Every clip of a show as ONE download, numbered '01- ', '02- ' ... in watch order.

    One tap for the whole show. A phone browser blocks or nags on twenty-six separate
    automatic downloads; a single file it just saves. Stored, not deflated: mp4 is
    already compressed, so deflate would burn CPU for nothing. Streamed through a
    bounded queue, so a multi-GB show never sits in RAM or in a temp file."""
    import zipfile, threading, queue as _q
    items = show_order(name)
    if not items:
        return file_error("Nothing to download for that show.",
                          "None of its clips are on the server right now.", 404)
    width = max(2, len(str(len(items))))
    device = device_of(request)
    q: _q.Queue = _q.Queue(maxsize=16)
    # Set when the phone stops reading (cancelled, closed, lost signal). Without
    # it the builder blocked forever on a full queue, holding every video file
    # open: one leaked thread per cancelled "Save all".
    gone = threading.Event()

    class Pipe:
        def write(self, b):
            if b:
                while True:
                    if gone.is_set():
                        raise BrokenPipeError("client went away")
                    try:
                        q.put(bytes(b), timeout=1)
                        break
                    except _q.Full:
                        continue
            return len(b)
        def flush(self):
            pass

    def build():
        try:
            with zipfile.ZipFile(Pipe(), "w", zipfile.ZIP_STORED, allowZip64=True) as zf:
                for i, j in enumerate(items, 1):
                    path = job_dir(j["id"]) / j["filename"]
                    if not path.exists():
                        continue
                    zi = zipfile.ZipInfo(numbered_name(j, i, width),
                                         time.localtime(path.stat().st_mtime)[:6])
                    zi.compress_type = zipfile.ZIP_STORED
                    with open(path, "rb") as src, zf.open(zi, "w", force_zip64=True) as dst:
                        shutil.copyfileobj(src, dst, 1024 * 1024)
            # only once the whole archive was written: a half-sent zip saved nothing
            for j in items:
                try:
                    mark_saved(j, device)
                except Exception:
                    pass
        except Exception as exc:
            print(f"[zip] {name}: {exc}", flush=True)
        finally:
            if not gone.is_set():
                q.put(None)

    threading.Thread(target=build, daemon=True).start()

    async def stream():
        try:
            while True:
                chunk = await asyncio.to_thread(q.get)
                if chunk is None:
                    break
                yield chunk
        finally:
            gone.set()          # normal end, cancel and disconnect all land here

    safe = re.sub(r'[\\/:*?"<>|]+', "", name).strip() or "show"
    return StreamingResponse(
        stream(), media_type="application/zip",
        headers={"Content-Disposition":
                 "attachment; filename=\"show.zip\"; filename*=UTF-8''"
                 + urllib.parse.quote(f"{safe}.zip")})


@app.get("/api/prefs")
async def prefs_list():
    return {"prefs": load_prefs(active_only=False)}


@app.post("/api/prefs")
async def prefs_add(payload: dict):
    text = str(payload.get("text") or "").strip()
    if not text:
        raise HTTPException(400, "empty preference")
    pol = "more" if str(payload.get("polarity")) == "more" else "less"
    terms = payload.get("terms") or []
    if isinstance(terms, str):
        terms = [terms]
    return add_pref(text, pol, terms)


@app.delete("/api/prefs/{pid}")
async def prefs_delete(pid: str):
    db().execute("DELETE FROM prefs WHERE id=?", (pid,))
    db().commit()
    return {"ok": True}


# ------------------------------------------------------------- playlists --
# Their own groupings of music. Auto groups (artist, mood) are computed in the
# browser from channel_name / music_tag; only the custom ones need storage.
def load_playlists() -> list[dict]:
    pls = [dict(r) for r in db().execute(
        "SELECT * FROM playlists ORDER BY position, created_at").fetchall()]
    items = db().execute(
        "SELECT playlist_id, job_id FROM playlist_items ORDER BY position, added_at").fetchall()
    by: dict[str, list[str]] = {}
    for r in items:
        by.setdefault(r["playlist_id"], []).append(r["job_id"])
    for p in pls:
        p["items"] = by.get(p["id"], [])
    return pls


@app.get("/api/playlists")
async def playlists_list():
    return {"playlists": load_playlists()}


@app.post("/api/playlists")
async def playlists_create(payload: dict):
    name = str(payload.get("name") or "").strip()[:80]
    if not name:
        raise HTTPException(400, "empty name")
    pid = uuid.uuid4().hex[:12]
    n = db().execute("SELECT COUNT(*) AS n FROM playlists").fetchone()["n"]
    db().execute("INSERT INTO playlists (id, name, created_at, position) VALUES (?,?,?,?)",
                 (pid, name, time.time(), n))
    for i, jid in enumerate(payload.get("items") or []):
        db().execute("INSERT OR IGNORE INTO playlist_items VALUES (?,?,?,?)",
                     (pid, str(jid), i, time.time()))
    db().commit()
    return {"id": pid, "name": name, "items": [str(j) for j in (payload.get("items") or [])]}


@app.patch("/api/playlists/{pid}")
async def playlists_update(pid: str, payload: dict):
    """Rename, and/or replace the full ordered item list (that is how reorder works)."""
    if not db().execute("SELECT 1 FROM playlists WHERE id=?", (pid,)).fetchone():
        raise HTTPException(404, "no such playlist")
    if "name" in payload:
        name = str(payload.get("name") or "").strip()[:80]
        if name:
            db().execute("UPDATE playlists SET name=? WHERE id=?", (name, pid))
    if isinstance(payload.get("items"), list):
        db().execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
        for i, jid in enumerate(payload["items"]):
            db().execute("INSERT OR IGNORE INTO playlist_items VALUES (?,?,?,?)",
                         (pid, str(jid), i, time.time()))
    db().commit()
    return {"ok": True}


@app.delete("/api/playlists/{pid}")
async def playlists_delete(pid: str):
    db().execute("DELETE FROM playlist_items WHERE playlist_id=?", (pid,))
    db().execute("DELETE FROM playlists WHERE id=?", (pid,))
    db().commit()
    return {"ok": True}


@app.post("/api/playlists/{pid}/items")
async def playlists_add_item(pid: str, payload: dict):
    jid = str(payload.get("job_id") or "")
    if not jid or jid not in JOBS:
        raise HTTPException(400, "unknown job")
    if not db().execute("SELECT 1 FROM playlists WHERE id=?", (pid,)).fetchone():
        raise HTTPException(404, "no such playlist")
    n = db().execute("SELECT COUNT(*) AS n FROM playlist_items WHERE playlist_id=?",
                     (pid,)).fetchone()["n"]
    db().execute("INSERT OR IGNORE INTO playlist_items VALUES (?,?,?,?)",
                 (pid, jid, n, time.time()))
    db().commit()
    return {"ok": True}


@app.delete("/api/playlists/{pid}/items/{jid}")
async def playlists_remove_item(pid: str, jid: str):
    db().execute("DELETE FROM playlist_items WHERE playlist_id=? AND job_id=?", (pid, jid))
    db().commit()
    return {"ok": True}


@app.get("/api/stats")
async def stats():
    lib = library_bytes()
    return {
        "free_gb": round(free_gb(), 1),
        "library_bytes": lib,
        "library_max_bytes": LIBRARY_MAX_GB * 1024**3,
        "library_count": len(library_entries()),
        "min_free_gb": MIN_FREE_GB,
        "ttl_days": LIBRARY_TTL_DAYS,
        "max_concurrent": MAX_CONCURRENT,
        "defaults": {"max_height": DEFAULT_MAX_HEIGHT, "audio_kbps": DEFAULT_AUDIO_KBPS},
        "reco_hitrate": reco_hitrate(),
        "embed_ok": embed_ok_cached(),
        "captions": embed_summary(),
        "ai": {"configured": bool(LLM_BASE_URL and LLM_MODEL),
               "reco": RECO_ENABLED, "learn": LEARN_ENABLED},
    }


@app.post("/api/playlist/attach")
async def playlist_attach(payload: dict):
    """Group videos already in the library under the playlist they came from.
    For items queued before the playlist was remembered: matches by video id,
    downloads nothing."""
    url = validate_url(payload.get("url", ""))
    info = await run_ytdlp_json(["--flat-playlist", url])
    if info.get("_type") != "playlist" or not info.get("id"):
        raise HTTPException(400, "that link is not a playlist")
    entries = [e for e in (info.get("entries") or []) if e]
    count = info.get("playlist_count") or len(entries)
    pos = {e.get("id"): e.get("playlist_index") or i + 1 for i, e in enumerate(entries)}
    matched = 0
    for row in db().execute("SELECT id, video_id FROM jobs").fetchall():
        idx = pos.get(row["video_id"])
        if idx is None:
            continue
        ref = {"playlist_id": info["id"], "playlist_title": info.get("title") or "playlist",
               "playlist_index": idx, "playlist_count": count}
        db().execute("UPDATE jobs SET playlist_id=:playlist_id, playlist_title=:playlist_title, "
                     "playlist_index=:playlist_index, playlist_count=:playlist_count "
                     "WHERE id=:id", {**ref, "id": row["id"]})
        if row["id"] in JOBS:
            JOBS[row["id"]].update(ref)
        matched += 1
    db().commit()
    recompute_shows(db())
    return {"title": info.get("title"), "count": count, "matched": matched}


@app.post("/api/probe")
async def probe(request: Request):
    body = await request.json()
    url = validate_url(body.get("url", ""))
    info = await run_ytdlp_json(["--flat-playlist", url])

    if info.get("_type") == "playlist":
        entries = []
        for i, e in enumerate((info.get("entries") or [])[:MAX_PLAYLIST_ITEMS]):
            if not e:
                continue
            eurl = entry_url(e, info)
            if not eurl:
                continue
            entries.append({
                "index": e.get("playlist_index") or i + 1,
                "url": eurl,
                "title": e.get("title") or "(untitled)",
                "duration": e.get("duration"),
                "thumbnail": (e.get("thumbnails") or [{}])[0].get("url"),
            })
        single = None
        vid = parse_qs(urlparse(url).query).get("v")
        if vid:
            single = f"https://www.youtube.com/watch?v={vid[0]}"
        return {
            "kind": "playlist",
            "id": info.get("id"),
            "title": info.get("title") or "playlist",
            "count": info.get("playlist_count") or len(entries),
            "truncated": len(info.get("entries") or []) > MAX_PLAYLIST_ITEMS,
            "entries": entries,
            "single_video_url": single,
            "heights": [], "codecs": [], "formats": [],
        }

    summary = summarise_formats(info)
    from_start_url = None
    if info.get("is_live") and (info.get("extractor_key") or "").lower().startswith("twitch"):
        # Twitch keeps a growing VOD of the ongoing broadcast when the channel
        # has VODs enabled; downloading it captures from the very start and
        # follows the live edge. Newest VOD while live = the current show.
        try:
            login = urlparse(info.get("webpage_url") or url).path.strip("/").split("/")[0]
            vods = await run_ytdlp_json(
                ["--flat-playlist", "--playlist-items", "1",
                 f"https://www.twitch.tv/{login}/videos"], timeout=60)
            entry = next((e for e in vods.get("entries") or [] if e), None)
            if entry:
                from_start_url = entry.get("url") or entry.get("webpage_url")
        except Exception:
            pass
    return {
        "kind": "video",
        "is_live": bool(info.get("is_live")),
        "from_start_url": from_start_url,
        "title": info.get("title") or url,
        "url": info.get("webpage_url") or url,
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "uploader": info.get("uploader"),
        **summary,
    }


def _playlist_ref(pl) -> dict | None:
    """The playlist an item was picked from, as the browser reported it."""
    if not isinstance(pl, dict) or not pl.get("id") or not pl.get("title"):
        return None
    def num(v):
        return v if isinstance(v, int) and 0 < v < 100000 else None
    return {"id": str(pl["id"])[:100], "title": str(pl["title"])[:300],
            "index": num(pl.get("index")), "count": num(pl.get("count"))}


@app.post("/api/enqueue")
async def enqueue(request: Request):
    body = await request.json()
    profile = body.get("profile") or {}
    items = body.get("items") or []
    if not items:
        raise HTTPException(400, "nothing to enqueue")
    if len(items) > MAX_PLAYLIST_ITEMS:
        raise HTTPException(400, f"refusing more than {MAX_PLAYLIST_ITEMS} items at once")

    created = []
    for item in items:
        url = validate_url(item.get("url", ""))
        job = new_job(url, profile, title=item.get("title"),
                      thumbnail=item.get("thumbnail"), duration=item.get("duration"),
                      playlist=_playlist_ref(item.get("playlist")),
                      lane="learn" if item.get("lane") == "learn" else None)
        # taking an offered suggestion is a positive signal: the user chose it
        preview_drop(job.get("video_id"))   # the real thing is coming
        if job.get("video_id"):
            db().execute("UPDATE reco_seen SET outcome='liked' "
                         "WHERE video_id=? AND outcome='offered'", (job["video_id"],))
        created.append(public(job))
        assert QUEUE
        QUEUE.put_nowait(job["id"])
        broadcast(job)
    db().commit()
    return {"jobs": created}


@app.get("/api/jobs")
async def list_jobs():
    ordered = sorted(JOBS.values(), key=lambda j: j["created_at"], reverse=True)
    return {"jobs": [public(j) for j in ordered]}


@app.post("/api/jobs/{jid}/cancel")
async def cancel(jid: str):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "no such job")
    if job["status"] not in ("queued", "running", "processing"):
        raise HTTPException(400, f"job is {job['status']}")
    job.update(status="cancelled", stage="", speed=None, eta=None)
    proc = PROCS.get(jid)
    if proc:
        kill_tree(proc)
    persist(job); broadcast(job)
    return {"ok": True}


@app.post("/api/jobs/{jid}/stop")
async def stop_recording(jid: str):
    """End a live recording and KEEP what was captured. Cancel discards;
    this is the one that respects the last two hours of footage."""
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "no such job")
    if not job.get("profile", {}).get("live"):
        raise HTTPException(400, "not a live recording")
    if job["status"] not in ("running", "processing"):
        raise HTTPException(400, f"job is {job['status']}")
    job["_stop"] = True
    job["stage"] = "stopping, finalising the file"
    proc = PROCS.get(jid)
    if proc:
        kill_tree(proc, signal.SIGINT)
    broadcast(job)
    return {"ok": True}


@app.delete("/api/jobs/{jid}")
async def delete_job(jid: str):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "no such job")
    if job["status"] in ("running", "processing"):
        raise HTTPException(400, "cancel it first")
    remember_seen(job)
    remove_files(jid)
    JOBS.pop(jid, None)
    db().execute("DELETE FROM jobs WHERE id = ?", (jid,))
    db().commit()
    broadcast({**job, "status": "deleted"})
    return {"ok": True}


@app.post("/api/like")
async def like_external(request: Request):
    """'I watched this on YouTube and want more like it', without downloading.
    Lands in the permanent ledger as a like: feeds the taste profile, weights
    the channel, adds new channels to the candidate pool, and guarantees the
    video itself is never suggested back."""
    url = validate_url((await request.json()).get("url", ""))
    info = await run_ytdlp_json([url])
    vid = info.get("id") or yt_video_id(url)
    if not vid:
        raise HTTPException(400, "could not identify that video")
    title = info.get("title") or url
    channel = info.get("channel") or info.get("uploader")
    db().execute(
        "INSERT INTO reco_seen (video_id, title, channel, channel_id, "
        "suggested_at, outcome) VALUES (?,?,?,?,?,'liked') "
        "ON CONFLICT(video_id) DO UPDATE SET outcome='liked', "
        "channel_id=COALESCE(excluded.channel_id, reco_seen.channel_id)",
        (vid, title, channel, info.get("channel_id"), time.time()))
    db().commit()
    existing = next((j for j in JOBS.values() if j.get("video_id") == vid), None)
    if existing:
        existing["rating"] = 1
        persist(existing); broadcast(existing)
    return {"ok": True, "title": title, "channel": channel}


@app.post("/api/reco/chat")
async def reco_chat(request: Request):
    """Conversational 'find me something'. The model asks a clarifying question
    when the request is vague, else searches; it also auto-saves any standing
    preference the user states, which then steers every recommendation."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    messages = body.get("messages") or []
    messages = [{"role": "user" if m.get("role") == "user" else "assistant",
                 "content": str(m.get("content") or "")[:1000]}
                for m in messages if m.get("content")][-12:]
    if not messages:
        raise HTTPException(400, "no messages")
    known = [p["text"] for p in load_prefs()]
    try:
        turn = await asyncio.to_thread(
            reco.chat_turn, LLM_BASE_URL, LLM_MODEL, messages, known)
    except Exception as exc:
        raise HTTPException(502, f"chat model failed: {str(exc)[:80]}")

    saved = []
    for pr in turn["prefs"]:
        rec = add_pref(pr["text"], pr["polarity"], pr["terms"])
        saved.append(rec)

    resp = {"reply": turn["reply"], "action": turn["action"], "saved_prefs": saved}
    if turn["action"] == "search":
        res = await run_suggest(turn["query"] or messages[-1]["content"], 10)
        resp["items"] = res.get("items", [])
        resp["query"] = turn["query"]
    return resp


@app.post("/api/reco/suggest")
async def reco_suggest(request: Request):
    """Search, rank, and RETURN candidates. Downloads nothing."""
    try:
        body = await request.json()
    except Exception:
        body = {}
    want = str(body.get("want") or "").strip()[:300]
    limit = max(1, min(int(body.get("limit") or 12), 24))
    return await run_suggest(want, limit)


async def run_suggest(want: str, limit: int = 12) -> dict:
    """The interactive search half: searches, embed-narrows (request-dominant,
    novelty-nudged, preference-aware), LLM-ranks, and RETURNS cards. Downloads
    nothing and skips the per-video probe, so it answers in seconds. Shared by
    the one-shot ask box and the chat."""
    t = gather_taste()
    if not t["weights"]:
        return {"items": [], "notes": ["no channel history yet"]}
    profile = reco.build_profile(t["loved"], t["fetched_pos"],
                                 t["disliked"], t["ignored"], t.get("cat_rates"))
    notes: list[str] = []
    try:
        await asyncio.to_thread(reco.llm_warmup, LLM_BASE_URL, LLM_MODEL)
        queries = await asyncio.to_thread(
            reco.invent_queries, LLM_BASE_URL, LLM_MODEL, profile, want)
    except Exception as exc:
        queries = [want] if want else []
        notes.append(f"query llm: {str(exc)[:60]}")

    cands: list[dict] = []
    for q in queries:
        try:
            info = await run_ytdlp_json(["--flat-playlist", f"ytsearch10:{q}"])
            for e in info.get("entries") or []:
                if e and e.get("id"):
                    cands.append({"video_id": e["id"],
                                  "title": e.get("title") or "",
                                  "channel": e.get("channel") or e.get("uploader") or "?",
                                  "channel_id": e.get("channel_id"),
                                  "duration": e.get("duration"),
                                  "why": f"search: {q}"})
        except HTTPException:
            notes.append(f"search failed: {q[:30]}")

    seen, uniq = set(), []
    for c in cands:
        # already in the library is the only hard exclusion: unlike the nightly
        # run, a thing the user was offered before and skipped is fair game when the user
        # has explicitly asked for it now
        if c["video_id"] in t["have_vids"] or c["video_id"] in seen:
            continue
        seen.add(c["video_id"])
        uniq.append(c)
    uniq = [c for c in uniq
            if c.get("duration") is None or c["duration"] >= RECO_MIN_SECONDS]

    pref_neg, pref_pos, pref_avoid = pref_anchors()
    saturated = saturated_channels()
    # On an explicit mood request, hard-exclude channels the library is already
    # full of: "something sad" should bring something new. This also
    # covers the small-pool path where the embed stage is skipped. Fallback keeps
    # them only if dropping them would leave almost nothing.
    if want and saturated:
        fresh_only = [c for c in uniq if (c.get("channel") or "") not in saturated]
        if len(fresh_only) >= 5:
            if len(fresh_only) < len(uniq):
                notes.append(f"dropped {len(uniq) - len(fresh_only)} from saturated channels")
            uniq = fresh_only

    # stage one: embedding similarity narrows to the closest ~24 so the LLM
    # makes the final call on genuinely relevant candidates instead of guessing
    # across 40 bare titles. Degrades to the raw pool if the embed server is down.
    pool = uniq
    if len(uniq) > 24:
        try:
            pos = [x[0] for x in t.get("fetched_pos", [])[:30]] + \
                  [x[0] for x in t.get("loved", [])[:20]] + pref_pos
            neg = list(t.get("disliked", [])) + list(t.get("ignored", [])) + pref_neg
            pool = await asyncio.to_thread(
                reco.embed_rerank, EMBED_URL, uniq, pos, neg, want, 24, saturated)
            notes.append(f"embed-narrowed {len(uniq)}->{len(pool)}")
        except Exception as exc:
            notes.append(f"embed: {str(exc)[:50]}")
            pool = uniq[:24]
    ranked = pool
    if pool:
        try:
            ranked = await asyncio.to_thread(
                reco.rank, LLM_BASE_URL, LLM_MODEL, profile, pool, limit, want, pref_avoid)
        except Exception as exc:
            notes.append(f"rank llm: {str(exc)[:60]}")
            ranked = pool[:limit]

    by_id = {c["video_id"]: c for c in uniq}
    out = []
    for r in ranked[:limit]:
        vid = r.get("video_id")
        base = by_id.get(vid, {})
        if not vid:
            continue
        out.append({
            "video_id": vid,
            "url": f"https://www.youtube.com/watch?v={vid}",
            # derived, not probed: saves a yt-dlp call per candidate
            "thumbnail": f"https://i.ytimg.com/vi/{vid}/hqdefault.jpg",
            "title": r.get("title") or base.get("title") or "",
            "channel": base.get("channel") or r.get("channel") or "?",
            "duration": base.get("duration"),
            "reason": r.get("reason") or base.get("why") or "",
        })
    return {"items": out, "queries": queries, "want": want, "notes": notes}


@app.post("/api/reco/run")
async def reco_run(request: Request):
    if not RECO_ENABLED:
        raise HTTPException(400, "recommendations are disabled")
    if RECO_STATE["running"]:
        raise HTTPException(409, "a run is already in progress")
    dry, want = False, ""
    try:
        body = await request.json()
        dry = bool(body.get("dry"))
        want = str(body.get("want") or "").strip()[:300]
    except Exception:
        pass
    asyncio.create_task(recommender_run("manual", dry=dry, want=want))
    return {"started": True, "dry": dry, "want": want}


@app.get("/api/reco/offers")
async def reco_offers():
    """Ranked picks the nightly run did NOT auto-download, for the Add tab to show
    as cards. Skips anything already in the library."""
    return {"items": offers_for(None)}


def offers_for(lane: str | None) -> list[dict]:
    """Offers of one lane: the fun ones (lane None) or the learning ones."""
    rows = db().execute(
        "SELECT video_id, title, channel, channel_id, reason, duration, suggested_at, topic "
        "FROM reco_seen WHERE outcome='offered' AND COALESCE(lane, '')=? "
        "ORDER BY suggested_at DESC LIMIT 30", (lane or "",)).fetchall()
    have = {j.get("video_id") for j in JOBS.values() if j.get("video_id")}
    out = []
    for r in rows:
        if r["video_id"] in have:
            continue
        reason = r["reason"] or ""
        out.append({"video_id": r["video_id"],
                    "url": f"https://www.youtube.com/watch?v={r['video_id']}",
                    "thumbnail": f"https://i.ytimg.com/vi/{r['video_id']}/hqdefault.jpg",
                    "title": r["title"] or "", "channel": r["channel"] or "?",
                    "duration": r["duration"], "topic": r["topic"] or "",
                    # "search: <query>" is plumbing, not a reason; old rows still carry it
                    "reason": "" if reason.startswith("search: ") else reason})
    return out


# ----------------------------------------------------------------- learn ---
def learn_payload() -> dict:
    """Everything the Learn tab needs beyond the job list it already has: the
    settings that shape it, the course, what the last run did, and offers.
    Courses are the series in the library, so any playlist can become one."""
    courses: dict[str, dict] = {}
    for j in JOBS.values():
        if j.get("status") == "done" and j.get("series"):
            c = courses.setdefault(j["series"], {"name": j["series"], "parts": 0, "done": 0,
                                                 "channel": j.get("channel_name") or ""})
            c["parts"] += 1
            c["done"] += 1 if j.get("completed") else 0
    return {"enabled": LEARN_ENABLED, "share": LEARN_SHARE,
            "share_label": dict(SHARE_CHOICES).get(LEARN_SHARE, f"1 in {LEARN_SHARE}"),
            "auto_per_night": RECO_AUTO_PICKS, "nightly": RECO_ENABLED,
            "topics": LEARN_TOPICS, "style": LEARN_STYLE,
            "course": learn_course(),
            "courses": sorted((c for c in courses.values() if c["parts"] >= 2),
                              key=lambda c: c["name"].lower()),
            "running": LEARN_STATE["running"], "busy": RECO_STATE["running"],
            "last": LEARN_STATE["last"], "next_run": RECO_STATE.get("next"),
            "offers": offers_for("learn"),
            "time": learn_hours(), "builds": builds_payload(),
            "built_total": db().execute("SELECT COUNT(*) FROM builds WHERE built_at IS NOT NULL").fetchone()[0],
            "hinting": HINT_LOCK.locked()}


@app.get("/api/learn")
async def learn_get():
    if db().execute("SELECT 1 FROM builds WHERE state='pending' AND COALESCE(hint,'')='' "
                    "AND COALESCE(hint_at,0)<? AND created_at>? LIMIT 1",
                    (time.time() - HINT_RETRY, time.time() - PROMPT_DAYS * 86400)).fetchone():
        kick_hints()                 # the AI box was off when the user finished it; try again now
    return learn_payload()


@app.post("/api/learn/run")
async def learn_run():
    """'Find more' on the Learn tab: one learn-lane pass that only OFFERS. A
    tap asks for choices; the nightly run is the one that downloads."""
    if not LEARN_ENABLED:
        raise HTTPException(400, "learning picks are off in Settings")
    if not LEARN_TOPICS:
        raise HTTPException(400, "add a topic or two in Settings first")
    if LEARN_STATE["running"] or RECO_STATE["running"]:
        raise HTTPException(409, "already looking")
    asyncio.create_task(learn_lane("manual", 0, 0))
    LEARN_STATE["running"] = True        # so the page's first poll already sees it
    return learn_payload()


@app.post("/api/learn/course")
async def learn_set_course(body: dict):
    name = str(body.get("name") or "").strip()
    if name and not any(j.get("series") == name for j in JOBS.values()):
        raise HTTPException(404, "no series by that name")
    kv_set("learn_course", name)
    return learn_payload()


@app.post("/api/jobs/{jid}/lane")
async def set_lane(jid: str, body: dict):
    """Move one item between Watch and Learn by hand. It moves its taste
    signal with it: the ledger row follows, and each lane's recommender only
    ever reads its own items."""
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "no such job")
    lane = "learn" if body.get("lane") == "learn" else None
    job["lane"] = lane
    persist(job)
    if job.get("video_id"):
        db().execute("UPDATE reco_seen SET lane=? WHERE video_id=?", (lane, job["video_id"]))
        db().commit()
    broadcast(job)
    return {"ok": True, "lane": lane}


# ---------------------------------------------------------------- builds ---
# Watching is not learning; building it by hand afterwards is. Each learning
# video the user finishes opens a one-line prompt, "what will you build from this?",
# and a plan moves planned -> built blind (from memory, no video, no AI) ->
# proved (it runs and the user can say why). Nothing nags: a plan untouched for 14
# days just shows as parked, and an unanswered prompt folds away after 14.
PROMPT_DAYS = 14
PARK_DAYS = 14
HINT_RETRY = 1800                      # the AI box may be off; ask again after this
HINT_LOCK = asyncio.Lock()
BUILD_STATES = ("planned", "blind", "proved", "skipped")


def log_learn_time(watched, at, dur: float) -> None:
    """Add seconds of learning video actually played to its hour. The player
    counts only real playback (a seek adds nothing), and the offline queue
    sends `at`, so minutes watched on the train land on the right day."""
    try:
        secs = float(watched or 0)
    except (TypeError, ValueError):
        return
    secs = min(secs, max(dur, 0) or 4 * 3600, 4 * 3600)
    if secs <= 0:
        return
    now = time.time()
    try:
        at = float(at) if at else now
    except (TypeError, ValueError):
        at = now
    if not (now - 30 * 86400 < at <= now + 60):
        at = now
    db().execute("INSERT INTO learn_time (hour, secs) VALUES (?,?) "
                 "ON CONFLICT(hour) DO UPDATE SET secs = secs + excluded.secs",
                 (int(at // 3600), secs))
    db().commit()


def learn_hours(weeks: int = 9) -> list[list]:
    """[hour, seconds] for the last `weeks` weeks; the page groups them into
    its own local weeks, so the server never has to know the timezone."""
    since = int((time.time() - weeks * 7 * 86400) // 3600)
    return [[r["hour"], round(r["secs"])] for r in db().execute(
        "SELECT hour, secs FROM learn_time WHERE hour >= ? ORDER BY hour", (since,))]


def build_rows() -> list[dict]:
    now = time.time()
    rows = [dict(r) for r in db().execute(
        "SELECT * FROM builds WHERE state != 'skipped' ORDER BY created_at DESC")]
    for b in rows:
        b["parked"] = (b["state"] == "planned"
                       and now - (b["updated_at"] or b["created_at"] or now) > PARK_DAYS * 86400)
    return rows


def builds_payload() -> list[dict]:
    cut = time.time() - PROMPT_DAYS * 86400
    keep = ("id", "job_id", "video_id", "source", "what", "hint", "state",
            "created_at", "updated_at", "built_at", "proved_at", "parked")
    return [{k: b[k] for k in keep} for b in build_rows()
            if not (b["state"] == "pending" and (b["created_at"] or 0) < cut)]


def open_build_prompt(job: dict) -> None:
    if db().execute("SELECT 1 FROM builds WHERE job_id=?", (job["id"],)).fetchone():
        return
    now = time.time()
    db().execute("INSERT INTO builds (job_id, video_id, source, what, state, created_at, updated_at) "
                 "VALUES (?,?,?,?,?,?,?)",
                 (job["id"], job.get("video_id"), job.get("title") or "", "", "pending", now, now))
    db().commit()
    kick_hints()


def caption_text(job: dict, limit: int = 6000) -> str:
    """The words of a video, from its cleaned caption sidecar: the start, the
    middle and the end, so a long lecture is not judged by its intro alone."""
    if not job.get("subs"):
        return ""
    try:
        raw = (job_dir(job["id"]) / job["subs"]).read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""
    lines, prev = [], ""
    for line in raw.splitlines():
        line = line.strip()
        if (not line or line == "WEBVTT" or "-->" in line or line.isdigit()
                or line.startswith(("Kind:", "Language:", "NOTE"))):
            continue
        if line != prev:
            lines.append(line)
        prev = line
    text = " ".join(lines)
    if len(text) <= limit:
        return text
    third = limit // 3
    mid = len(text) // 2
    return " ... ".join((text[:third], text[mid - third // 2: mid + third // 2], text[-third:]))


def kick_hints() -> None:
    if not HINT_LOCK.locked():
        asyncio.create_task(fill_hints())


async def fill_hints() -> None:
    """Ask the local AI for a build idea for each open prompt that has none,
    newest first. One at a time; if the AI box is down, stop and let the next
    visit to the Learn tab try again."""
    async with HINT_LOCK:
        now = time.time()
        rows = db().execute(
            "SELECT id, job_id, source FROM builds WHERE state='pending' AND COALESCE(hint,'')='' "
            "AND COALESCE(hint_at,0)<? AND created_at>? ORDER BY created_at DESC LIMIT 3",
            (now - HINT_RETRY, now - PROMPT_DAYS * 86400)).fetchall()
        for r in rows:
            db().execute("UPDATE builds SET hint_at=? WHERE id=?", (time.time(), r["id"]))
            db().commit()
            job = JOBS.get(r["job_id"]) or {}
            try:
                hint = await asyncio.to_thread(reco.suggest_build, LLM_BASE_URL, LLM_MODEL,
                                               r["source"] or job.get("title") or "",
                                               caption_text(job))
            except Exception as exc:
                print(f"[builds] hint failed: {type(exc).__name__}: {str(exc)[:80]}", flush=True)
                break
            if hint:
                db().execute("UPDATE builds SET hint=? WHERE id=? AND state='pending'", (hint, r["id"]))
                db().commit()


@app.post("/api/builds/{bid}")
async def build_update(bid: int, body: dict):
    """One step of a build: plan it (with their line), skip it, built blind,
    proved, or pick a parked one back up. `what` edits the line alone."""
    row = db().execute("SELECT * FROM builds WHERE id=?", (bid,)).fetchone()
    if not row:
        raise HTTPException(404, "no such build")
    b, now = dict(row), time.time()
    what = body.get("what")
    if what is not None:
        what = re.sub(r"\s+", " ", str(what)).strip()[:160]
    state = body.get("state") or b["state"]
    if state not in BUILD_STATES and state != b["state"]:
        raise HTTPException(422, f"state must be one of {', '.join(BUILD_STATES)}")
    if state == "planned" and not (what or b["what"]):
        raise HTTPException(422, "Say in one line what you will build.")
    b["what"] = what if what is not None else b["what"]
    b["state"] = state
    b["updated_at"] = now              # also how a parked plan is picked back up
    # a step back (a mis-tap undone) takes its count back with it
    b["built_at"] = (b["built_at"] or now) if state in ("blind", "proved") else None
    b["proved_at"] = (b["proved_at"] or now) if state == "proved" else None
    db().execute("UPDATE builds SET what=?, state=?, updated_at=?, built_at=?, proved_at=? WHERE id=?",
                 (b["what"], b["state"], b["updated_at"], b["built_at"], b["proved_at"], bid))
    db().commit()
    return learn_payload()


@app.delete("/api/builds/{bid}")
async def build_delete(bid: int):
    db().execute("DELETE FROM builds WHERE id=?", (bid,))
    db().commit()
    return learn_payload()


# ------------------------------------------------------------ previews ---
# A suggestion is a guess, and a thumbnail plus a title is a thin thing to decide
# on. A preview is three 20 s bits (start, a third in, two thirds in) fetched by
# the server, so the phone still never talks to YouTube. Never a library item: no
# job, no play count, no taste signal.
PREVIEW_DIR = TEMP_DIR / "previews"
PREVIEW_TTL = 24 * 3600
PREVIEW_MAX_BYTES = 500 * 1024**2
PREVIEW_BIT = 20
PREVIEW_LOCK = asyncio.Lock()          # one at a time, so it never starves real downloads
_VID_RE = re.compile(r"^[A-Za-z0-9_-]{11}$")


def preview_path(vid: str) -> Path:
    return PREVIEW_DIR / f"{vid}.mp4"


def preview_drop(vid: str | None) -> None:
    if vid and _VID_RE.match(vid):
        preview_path(vid).unlink(missing_ok=True)


def preview_sweep() -> None:
    """Expire after a day, then trim oldest-first to the size cap."""
    if not PREVIEW_DIR.exists():
        return
    now = time.time()
    files = sorted(PREVIEW_DIR.glob("*.mp4"), key=lambda f: f.stat().st_mtime)
    for f in files:
        if now - f.stat().st_mtime > PREVIEW_TTL:
            f.unlink(missing_ok=True)
    files = [f for f in files if f.exists()]
    total = sum(f.stat().st_size for f in files)
    while files and total > PREVIEW_MAX_BYTES:
        f = files.pop(0)
        total -= f.stat().st_size
        f.unlink(missing_ok=True)
    for junk in PREVIEW_DIR.glob("*.part*"):       # a build that died midway
        if now - junk.stat().st_mtime > 600:
            shutil.rmtree(junk, ignore_errors=True) if junk.is_dir() else junk.unlink(missing_ok=True)


def preview_starts(duration) -> list[int]:
    d = int(duration or 0)
    if d < 3 * PREVIEW_BIT * 2:        # short video (or unknown length): one minute from the top
        return [0]
    return [0, d // 3, 2 * d // 3]


async def build_preview(vid: str, duration) -> list[int]:
    starts = preview_starts(duration)
    bit = PREVIEW_BIT if len(starts) > 1 else 3 * PREVIEW_BIT
    work = PREVIEW_DIR / f"{vid}.part"
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    try:
        h = "[height<=480]"
        fmt = "/".join([f"bv*[vcodec^=avc1]{h}+ba[ext=m4a]{ORIG_AUDIO}",
                        f"bv*[vcodec^=avc1]{h}+ba[ext=m4a]", f"b[vcodec^=avc1]{h}",
                        f"bv*{h}+ba", f"b{h}", "b"])
        cmd = [YTDLP, "--ffmpeg-location", FFMPEG_DIR, "--no-color", "--no-playlist",
               "--quiet", "--no-warnings", "-f", fmt, "--merge-output-format", "mp4",
               *POT_ARGS, *NET_ARGS,
               "-o", str(work / "bit-%(section_start)08d.%(ext)s")]
        for st in starts:
            cmd += ["--download-sections", f"*{st}-{st + bit}"]
        cmd.append(f"https://www.youtube.com/watch?v={vid}")
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
            start_new_session=True)
        try:
            _, err = await asyncio.wait_for(proc.communicate(), timeout=240)
        except asyncio.TimeoutError:
            kill_tree(proc)
            raise HTTPException(504, "YouTube was too slow to hand over the preview")
        bits = sorted(work.glob("bit-*.mp4"))
        if not bits:
            tail = (err or b"").decode("utf-8", "replace").strip().splitlines()[-1:]
            raise HTTPException(502, "preview failed: " + (tail[0] if tail else "no file came back"))
        lst = work / "list.txt"
        lst.write_text("".join(f"file '{b.name}'\n" for b in bits))
        ffmpeg = str(Path(FFMPEG_DIR) / "ffmpeg") if (Path(FFMPEG_DIR) / "ffmpeg").exists() else "ffmpeg"
        out = work / "joined.mp4"
        proc = await asyncio.create_subprocess_exec(
            ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "concat", "-safe", "0",
            "-i", str(lst), "-c", "copy", "-movflags", "+faststart",
            # every bit keeps its own source clock; reset or players show phantom length
            "-avoid_negative_ts", "make_zero", "-y", str(out),
            stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        _, err = await proc.communicate()
        if proc.returncode != 0 or not out.exists():
            raise HTTPException(502, "preview join failed: " + (err or b"").decode()[-200:])
        os.replace(out, preview_path(vid))
        return starts
    finally:
        shutil.rmtree(work, ignore_errors=True)


@app.post("/api/reco/preview/{vid}")
async def reco_preview(vid: str):
    """Make (or reuse) the sample. Held open until it exists; the card shows a
    spinner meanwhile. Returns where the bits were cut, for the label."""
    if not _VID_RE.match(vid):
        raise HTTPException(400, "bad video id")
    row = db().execute("SELECT duration FROM reco_seen WHERE video_id=?", (vid,)).fetchone()
    if not row:
        raise HTTPException(404, "not a suggestion")
    starts = preview_starts(row["duration"])
    if not preview_path(vid).exists():
        async with PREVIEW_LOCK:
            if not preview_path(vid).exists():
                preview_sweep()
                starts = await build_preview(vid, row["duration"])
    return {"url": f"/api/reco/preview/{vid}/file", "starts": starts,
            "bit": PREVIEW_BIT if len(starts) > 1 else 3 * PREVIEW_BIT}


@app.get("/api/reco/preview/{vid}/file")
async def reco_preview_file(vid: str):
    if not _VID_RE.match(vid) or not preview_path(vid).exists():
        raise HTTPException(404, "no preview")
    return FileResponse(preview_path(vid), media_type="video/mp4",
                        headers={"Accept-Ranges": "bytes", "Cache-Control": "no-store"})


@app.post("/api/reco/offers/{vid}/dismiss")
async def dismiss_offer(vid: str):
    """'Not for me'. An explicit, instant negative - the signal the picker most
    lacked, since before this the only 'no' was ignoring a download until it was
    evicted."""
    db().execute("UPDATE reco_seen SET outcome='rejected' WHERE video_id=?", (vid,))
    db().commit()
    preview_drop(vid)
    return {"ok": True}


@app.get("/api/reco/status")
async def reco_status():
    return {"running": RECO_STATE["running"], "enabled": RECO_ENABLED,
            "last": RECO_STATE["last"], "next": RECO_STATE["next"],
            "time": RECO_TIME, "tz": RECO_TZ}


@app.post("/api/jobs/{jid}/requeue")
async def requeue(jid: str):
    """Fetch an evicted or failed item again, same url, same profile."""
    old = JOBS.get(jid)
    if not old:
        raise HTTPException(404, "no such job")
    if old["status"] in ("queued", "running", "processing"):
        raise HTTPException(400, f"already {old['status']}")
    job = new_job(old["url"], old.get("profile") or {}, title=old.get("title"),
                  thumbnail=old.get("thumbnail"), duration=old.get("duration"),
                  channel_id=old.get("channel_id"),
                  channel_name=old.get("channel_name"),
                  video_id=old.get("video_id"))
    assert QUEUE
    QUEUE.put_nowait(job["id"])
    broadcast(job)
    return {"job": public(job)}


MEDIA_TYPES = {".mp4": "video/mp4", ".mp3": "audio/mpeg", ".m4a": "audio/mp4",
               ".webm": "video/webm", ".mkv": "video/x-matroska"}


@app.post("/api/jobs/{jid}/rate")
async def rate(jid: str, request: Request):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "no such job")
    if not job.get("video_id"):
        raise HTTPException(400, "recordings and Twitch items sit outside "
                                 "the rating system on purpose")
    val = (await request.json()).get("rating")
    if val not in (1, -1, 0):
        raise HTTPException(400, "rating must be 1, -1 or 0")
    job["rating"] = val or None
    # an explicit rating outranks the implicit fetched/ignored signals
    if val == 1:
        reco_outcome(job, "liked")
    elif val == -1:
        reco_outcome(job, "rejected")
    elif job.get("source") == "auto":
        reco_outcome(job, "queued")
    persist(job); broadcast(job)
    return {"ok": True, "rating": job["rating"]}


@app.post("/api/jobs/{jid}/progress")
async def save_progress(jid: str, payload: dict):
    """Where the user is in a clip, and whether the user finished it.

    Finishing (past 90%) is the strongest taste signal there is - far better
    than 'opened', which fires whether the user watched ten seconds or the whole
    thing. The recommender reads `completed` as the real positive."""
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "no such job")
    PLAYING[jid] = time.time()     # the player's heartbeat: the caption embedder yields to it
    pos = float(payload.get("position") or 0)
    dur = float(payload.get("duration") or job.get("duration") or 0)
    job["position"] = pos
    done = dur > 0 and pos / dur >= 0.90
    first = done and not job.get("completed_at")
    if done:
        job["completed"] = 1
        job["position"] = 0          # a finished clip restarts, not resumes
    if first:
        job["completed_at"] = time.time()   # the Learn tab counts finishes per week
    db().execute("UPDATE jobs SET position=?, completed=?, completed_at=? WHERE id=?",
                 (job["position"], job.get("completed"), job.get("completed_at"), jid))
    db().commit()
    learning = is_learn(job)
    if learning:
        log_learn_time(payload.get("watched"), payload.get("at"), dur)
    if first and learning:
        open_build_prompt(job)       # "what will you build from this?" waits on Learn
    if first:
        broadcast(job)               # once, so the other devices move Continue along
    return {"ok": True, "completed": bool(done)}


@app.get("/api/jobs/{jid}/stream")
async def stream_media(jid: str, request: Request):
    job = JOBS.get(jid)
    if not job or job["status"] != "done" or not job.get("filename"):
        raise HTTPException(404, "no media for that job")
    path = job_dir(jid) / job["filename"]
    if not path.exists():
        raise HTTPException(410, "file is no longer on the server")
    STREAMING[jid] = time.time()      # never evict what someone is watching
    rng = (request.headers.get("range") or "").strip().lower()
    if not rng or rng.startswith("bytes=0-"):
        # a fresh play, not a mid-seek: engagement, counted once per play.
        # Without this, watching inline would leave delivered_count at 0 and
        # the eviction order would treat every watched video as dead weight.
        job["delivered_count"] = (job.get("delivered_count") or 0) + 1
        job["delivered_at"] = job["last_access"] = time.time()
        persist(job); broadcast(job)
    else:
        job["last_access"] = time.time()
    return FileResponse(
        path,
        media_type=MEDIA_TYPES.get(path.suffix.lower(), "application/octet-stream"),
        headers={"Accept-Ranges": "bytes", "Cache-Control": "no-store"},
    )


SUBS_BACKFILL: dict = {"running": False, "total": 0, "done": 0, "found": 0, "failed": 0, "rate_limited": False}


async def fetch_subs(j: dict) -> str:
    """Ask YouTube for one library video's captions and record what lands.
    Returns 'found', 'none' (YouTube has none), 'rate' (429 and nothing new
    landed, so try again later) or 'missing' (job dir gone). An existing
    track is only replaced when a better one arrives."""
    directory = job_dir(j["id"])
    if not directory.exists():
        return "missing"

    def raws() -> dict:
        return {p.name: p.stat().st_mtime for p in directory.glob("*.vtt")
                if not p.name.endswith(".clean.vtt")}

    before = raws()
    cmd = [YTDLP, "--ffmpeg-location", FFMPEG_DIR, "--no-color", "--no-playlist",
           "--skip-download", "--write-subs", "--write-auto-subs",
           *sub_lang_args(j.get("lang")), "--convert-subs", "vtt",
           # a video's auto-translated track 429ing must not lose its -orig one
           "--ignore-errors",
           # the spoken language, for rows downloaded before it was recorded;
           # --print implies --simulate, which would skip the captions too
           "--no-simulate", "--print", "video:YTLANG|%(language)s",
           *POT_ARGS, *NET_ARGS,
           "-o", str(directory / "%(title)s [%(id)s].%(ext)s"),
           f"https://www.youtube.com/watch?v={j['video_id']}"]
    out = err = b""
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE)
        out, err = await asyncio.wait_for(proc.communicate(), timeout=90)
    except Exception:
        pass
    for line in out.decode("utf-8", "replace").splitlines():
        if line.startswith("YTLANG|") and _spoken(line[7:].strip()):
            j["lang"] = line[7:].strip()
    # only a new track in the spoken language counts: a dub's <lang>-orig landing
    # while the English one 429s is still "try again later"
    now = raws()
    wanted = {p.name for p in _sub_pool([directory / k for k in now], j.get("lang"))}
    fresh = any(before.get(k) != v for k, v in now.items() if k in wanted)
    if not fresh and (b"429" in err or b"Too Many Requests" in err):
        return "rate"
    subs, lang = finalize_subs(directory, j.get("lang"))
    j["subs"] = subs or ""          # "" = checked, YouTube has no captions for it
    j["subs_lang"] = lang or (j.get("subs_lang") if subs else None)
    db().execute("UPDATE jobs SET subs=?, subs_lang=?, lang=? WHERE id=?",
                 (j["subs"], j["subs_lang"], j.get("lang"), j["id"]))
    db().commit()
    broadcast(j)
    if subs:
        kick_embed()
    return "found" if subs else "none"


async def _subs_backfill() -> None:
    """Fetch captions for library videos downloaded before subtitles existed.
    Paced one at a time - subtitle pulls are tiny, but 250 rapid hits is
    exactly the burst that got this connection bot-flagged before."""
    try:
        targets = [j for j in list(JOBS.values())
                   if j.get("status") == "done" and j.get("video_id")
                   and j.get("subs") is None      # None = never checked; "" = checked, none exist
                   and (j.get("profile") or {}).get("mode") != "audio"
                   and not (j.get("profile") or {}).get("live")
                   and j.get("filename")]
        SUBS_BACKFILL.update(total=len(targets), done=0, found=0, failed=0,
                             running=True, rate_limited=False)
        consecutive_429 = 0
        for j in targets:
            if not SUBS_BACKFILL["running"]:
                break                      # cancelled
            got = await fetch_subs(j)
            # Back off HARD on rate limiting. Hammering through 429s is exactly
            # what gets the connection flagged; three in a row and this run bows
            # out, leaving the rest for a later resume (the cron spaces runs far
            # enough apart that the limit clears between them).
            if got == "rate":
                consecutive_429 += 1
                if consecutive_429 >= 3:
                    SUBS_BACKFILL["rate_limited"] = True
                    break
                await asyncio.sleep(30)
                continue                    # retry this one on the next resume
            consecutive_429 = 0
            SUBS_BACKFILL["found" if got == "found" else "failed"] += 1
            SUBS_BACKFILL["done"] += 1
            if got != "missing":
                await asyncio.sleep(2.5)    # polite pacing
    finally:
        SUBS_BACKFILL["running"] = False


@app.post("/api/jobs/{jid}/subs/refetch")
async def subs_refetch(jid: str):
    """Re-ask YouTube for one video's captions, e.g. after adding a caption
    language, for a video captioned with a translation before. The old
    track stays unless a new one lands."""
    j = JOBS.get(jid)
    if not j or j.get("status") != "done" or not j.get("video_id"):
        raise HTTPException(404, "no such finished video")
    got = await fetch_subs(j)
    return {"result": got, "subs": j.get("subs"), "subs_lang": j.get("subs_lang")}


@app.post("/api/subs/reclean")
async def subs_reclean(ids: str = ""):
    """Re-clean every job that has raw .vtt on disk (e.g. written by an earlier
    backfill before cleaning existed), or only `ids` (comma separated). No
    YouTube calls. Every re-cleaned track is re-embedded, which rewrites its
    mp4, so on the whole library this is a full rewrite of every file."""
    only = {i for i in ids.split(",") if i}
    n = 0
    for j in list(JOBS.values()):
        if j.get("status") != "done" or (only and j["id"] not in only):
            continue
        d = job_dir(j["id"])
        if not d.exists() or not any(d.glob("*.vtt")):
            continue
        name, lang = finalize_subs(d, j.get("lang"))
        if name and (name != j.get("subs") or (lang and lang != j.get("subs_lang"))):
            j["subs"] = name
            j["subs_lang"] = lang or j.get("subs_lang")
            db().execute("UPDATE jobs SET subs=?, subs_lang=? WHERE id=?",
                         (name, j["subs_lang"], j["id"]))
            broadcast(j)
            n += 1
    db().commit()
    kick_embed()              # a re-cleaned track has a newer mtime: re-embed it
    return {"recleaned": n}


@app.post("/api/subs/backfill")
async def subs_backfill_start():
    if SUBS_BACKFILL["running"]:
        return {"started": False, "reason": "already running", **SUBS_BACKFILL}
    asyncio.create_task(_subs_backfill())
    return {"started": True}


@app.get("/api/subs/backfill")
async def subs_backfill_status():
    pending = sum(1 for j in JOBS.values()
                  if j.get("status") == "done" and j.get("video_id")
                  and j.get("subs") is None
                  and (j.get("profile") or {}).get("mode") != "audio"
                  and not (j.get("profile") or {}).get("live")
                  and j.get("filename"))
    return {**SUBS_BACKFILL, "pending": pending}


@app.post("/api/subs/backfill/stop")
async def subs_backfill_stop():
    SUBS_BACKFILL["running"] = False
    return {"stopped": True}


# ------------------------------------------------------ captions in the mp4 --
# The app's own player reads the cleaned sidecar .vtt, so captions never left
# the server: a downloaded mp4 had none. This bakes the cleaned track into the
# library file itself as a soft mov_text stream (stream copy, no re-encode, a
# few seconds per GB), flagged default so VLC / MX Player show it on open.
# Browsers ignore the in-band track, so in-app playback is unchanged.
#
# One file at a time, newest first, at idle disk/CPU priority. Every rewrite is
# written to a temp file, verified (same duration, nothing missing, caption
# track present) and only then swapped in with os.replace, so a crash or a bad
# mux can never cost the original. A file streamed in the last 15 min is left
# alone: swapping bytes under a seeking player breaks its range requests.
# subs_embedded stores the .vtt mtime it embedded, so a re-cleaned track is
# re-embedded once and nothing is ever processed twice.
EMBED: dict = {"paused": False, "running": False, "current": "", "embedded": 0,
               "failed": 0, "last_error": "", "waiting": ""}
EMBEDDING: set = set()                 # mid-rewrite: never evict these
_EMBED_FAILED: dict[str, float] = {}   # jid -> vtt mtime that failed: do not retry the same input
_EMBED_DEFER: dict[str, float] = {}    # jid -> not before (busy / no space)
_embed_kick: "asyncio.Event | None" = None
STREAM_QUIET_S = 15 * 60
# On hosts whose disk scheduler is 'none', ionice's idle class is ignored
# and a merge competes with playback at full speed. The player POSTs progress
# every ~5s while anything plays (video or audio, PC or phone); that heartbeat
# is the real "someone is watching" signal. A request timestamp is not: a
# browser can play a whole video over one long-lived range request.
PLAYING: dict[str, float] = {}         # jid -> last progress heartbeat
WATCHING_S = 45                        # any heartbeat this recent = yield the disk


def _someone_watching(since: float = 0) -> bool:
    last = max(PLAYING.values(), default=0)
    return last > since and time.time() - last < WATCHING_S


def kick_embed() -> None:
    if _embed_kick is not None:
        _embed_kick.set()


def _embed_target(j: dict):
    if j.get("status") != "done" or not j.get("subs") or not j.get("filename"):
        return None
    if not str(j["filename"]).lower().endswith(".mp4"):
        return None
    d = job_dir(j["id"])
    video, vtt = d / j["filename"], d / j["subs"]
    if not vtt.name.endswith(".vtt"):
        return None
    try:
        m = vtt.stat().st_mtime
        if not video.exists():
            return None
    except OSError:
        return None
    if (j.get("subs_embedded") or 0) >= m or _EMBED_FAILED.get(j["id"]) == m:
        return None
    return video, vtt, m


def embed_pending() -> list[dict]:
    out = [j for j in JOBS.values() if _embed_target(j)]
    out.sort(key=lambda j: -(j.get("finished_at") or j.get("created_at") or 0))
    return out


async def _probe_media(p: Path) -> "dict | None":
    try:
        proc = await asyncio.create_subprocess_exec(
            str(Path(FFMPEG_DIR) / "ffprobe"), "-v", "error",
            "-show_entries", "stream=codec_type:format=duration", "-of", "json", str(p),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL)
        out, _e = await asyncio.wait_for(proc.communicate(), timeout=120)
        d = json.loads(out or b"{}")
        types = [st.get("codec_type") for st in d.get("streams", [])]
        return {"duration": float((d.get("format") or {}).get("duration") or 0),
                "v": types.count("video"), "a": types.count("audio"),
                "s": types.count("subtitle")}
    except Exception:
        return None


async def embed_one(j: dict) -> str:
    """ok | skip | busy | nospace | fail"""
    tgt = _embed_target(j)
    if not tgt:
        return "skip"
    video, vtt, m = tgt
    size = video.stat().st_size
    if shutil.disk_usage(video.parent).free < size + 2 * 1024**3:
        return "nospace"
    tmp = video.with_name(video.stem + ".embedtmp.mp4")
    mark = STREAMING.get(j["id"], 0)
    pmark = PLAYING.get(j["id"], 0)
    started = time.time()
    EMBEDDING.add(j["id"])
    try:
        code, label = lang_meta(j.get("subs_lang") or sub_langs()[0])
        cmd = ["nice", "-n", "19", "ionice", "-c3",
               str(Path(FFMPEG_DIR) / "ffmpeg"), "-y", "-loglevel", "error",
               "-i", str(video), "-i", str(vtt),
               # only video+audio from the file: a re-embed drops the old caption
               # track instead of stacking a second one
               "-map", "0:v", "-map", "0:a?", "-map", "1:0",
               "-c", "copy", "-c:s", "mov_text",
               "-metadata:s:s:0", f"language={code}", "-metadata:s:s:0", f"title={label}",
               "-disposition:s:0", "default",
               "-movflags", "+faststart", str(tmp)]
        proc = await asyncio.create_subprocess_exec(
            *cmd, stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
        comm = asyncio.create_task(proc.communicate())
        # a multi-GB merge is a minute of saturated disk: if the user presses play
        # meanwhile, stop at once instead of finishing it under their video
        while not comm.done():
            await asyncio.wait({comm}, timeout=2)
            if not comm.done() and _someone_watching(since=started):
                try:
                    proc.kill()
                except ProcessLookupError:
                    pass
                await comm
                return "yield"
        _o, err = comm.result()
        if proc.returncode != 0 or not tmp.exists():
            raise RuntimeError((err or b"").decode(errors="replace").strip()[-160:]
                               or f"ffmpeg exit {proc.returncode}")
        a, b = await _probe_media(video), await _probe_media(tmp)
        if not a or not b:
            raise RuntimeError("could not read the result back")
        if abs(a["duration"] - b["duration"]) > 1.0:
            raise RuntimeError(f"duration changed {a['duration']:.1f}s -> {b['duration']:.1f}s")
        if b["v"] < a["v"] or b["a"] < a["a"] or b["s"] < 1:
            raise RuntimeError(f"streams missing {a} -> {b}")
        if tmp.stat().st_size < size * 0.98:
            raise RuntimeError("result is smaller than the original")
        if STREAMING.get(j["id"], 0) != mark or PLAYING.get(j["id"], 0) != pmark:
            return "busy"              # the user started watching mid-embed: never swap under a player
        if JOBS.get(j["id"]) is not j or j.get("status") != "done":
            return "skip"              # deleted or evicted meanwhile
        os.replace(tmp, video)
        j["filesize"] = video.stat().st_size
        j["subs_embedded"] = m
        db().execute("UPDATE jobs SET subs_embedded=?, filesize=? WHERE id=?",
                     (m, j["filesize"], j["id"]))
        db().commit()
        broadcast(j)
        return "ok"
    except Exception as exc:
        _EMBED_FAILED[j["id"]] = m
        EMBED["failed"] += 1
        EMBED["last_error"] = f"{(j.get('title') or j['id'])[:40]}: {str(exc)[:120]}"
        print(f"[embed] {j['id']} failed: {exc}", flush=True)
        return "fail"
    finally:
        EMBEDDING.discard(j["id"])
        tmp.unlink(missing_ok=True)    # no-op after a successful replace


async def _embed_wait(timeout: float) -> None:
    try:
        await asyncio.wait_for(_embed_kick.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    _embed_kick.clear()


async def embed_worker() -> None:
    global _embed_kick
    _embed_kick = asyncio.Event()
    await asyncio.sleep(20)              # let startup settle first
    while True:
        try:
            if EMBED["paused"] or not EMBED_SUBS:
                EMBED.update(running=False, current="")
                await _embed_wait(600)
                continue
            if _someone_watching():
                EMBED.update(running=False, current="", waiting="playback")
                await asyncio.sleep(15)
                continue
            EMBED["waiting"] = ""
            now = time.time()
            todo = [j for j in embed_pending()
                    if now - STREAMING.get(j["id"], 0) >= STREAM_QUIET_S
                    and now - PLAYING.get(j["id"], 0) >= STREAM_QUIET_S
                    and _EMBED_DEFER.get(j["id"], 0) <= now]
            if not todo:
                EMBED.update(running=False, current="")
                await _embed_wait(300)
                continue
            j = todo[0]
            EMBED.update(running=True, current=j.get("title") or j["id"])
            res = await embed_one(j)
            if res == "ok":
                EMBED["embedded"] += 1
            elif res == "busy":
                _EMBED_DEFER[j["id"]] = time.time() + STREAM_QUIET_S
            elif res == "yield":
                pass                    # loop top waits out the playback, then retries it
            elif res == "nospace":
                _EMBED_DEFER[j["id"]] = time.time() + 1800
                EMBED["last_error"] = "not enough free disk for a temporary copy"
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[embed] worker error: {exc}", flush=True)
            await asyncio.sleep(60)


_embed_cache: dict = {"t": 0.0, "pend": 0, "done": 0}


def embed_summary() -> dict:
    now = time.time()
    if now - _embed_cache["t"] > 10:
        _embed_cache.update(t=now, pend=len(embed_pending()), done=sum(
            1 for j in JOBS.values()
            if j.get("status") == "done" and (j.get("subs_embedded") or 0) > 0))
    return {"remaining": _embed_cache["pend"], "with_captions": _embed_cache["done"],
            "running": EMBED["running"], "paused": EMBED["paused"],
            "waiting": EMBED.get("waiting", ""),
            "current": EMBED["current"] if EMBED["running"] else "",
            "failed": EMBED["failed"], "last_error": EMBED["last_error"]}


@app.get("/api/subs/embed")
async def embed_status():
    return embed_summary()


@app.post("/api/subs/embed/pause")
async def embed_pause():
    EMBED["paused"] = True
    _embed_cache["t"] = 0
    return embed_summary()


@app.post("/api/subs/embed/resume")
async def embed_resume():
    EMBED["paused"] = False
    _embed_cache["t"] = 0
    kick_embed()
    return embed_summary()


@app.get("/api/jobs/{jid}/subs")
async def subs(jid: str):
    """The caption track (in subs_lang) for the player's
    <track>. no-cache: a refetch rewrites it in place, and with only a
    Last-Modified the browser would keep serving the old language for hours."""
    job = JOBS.get(jid)
    if not job or not job.get("subs"):
        raise HTTPException(404, "no subtitles")
    path = job_dir(jid) / job["subs"]
    if not path.exists():
        raise HTTPException(404, "subtitle file missing")
    return FileResponse(path, media_type="text/vtt", headers={"Cache-Control": "no-cache"})


@app.get("/api/jobs/{jid}/thumb")
async def thumb(jid: str):
    job = JOBS.get(jid)
    if not job:
        raise HTTPException(404, "no such job")
    p = job_dir(jid) / "thumb.jpg"
    if p.exists():
        return FileResponse(p, media_type="image/jpeg",
                            headers={"Cache-Control": "private, max-age=604800"})
    if str(job.get("thumbnail") or "").startswith(("https://", "http://")):
        return RedirectResponse(job["thumbnail"])
    raise HTTPException(404, "no thumbnail")


_PHONE_UA = re.compile(r"Mobi|Android|iPhone|iPad|iPod", re.I)


def device_of(request: Request) -> str:
    """'phone' or 'pc', from the User-Agent of whoever pulled the file."""
    return "phone" if _PHONE_UA.search(request.headers.get("user-agent", "")) else "pc"


def mark_saved(job: dict, device: str) -> None:
    """Remember that a copy now lives on that kind of device. Separate from
    delivered_count on purpose: that counter is bumped by playing AND saving and
    feeds the recommender's taste, so it cannot say where a file went."""
    col = "saved_phone" if device == "phone" else "saved_pc"
    job[col] = time.time()
    db().execute(f"UPDATE jobs SET {col}=? WHERE id=?", (job[col], job["id"]))
    db().commit()
    broadcast(job)


def numbered_name(job: dict, n: int | None, width: int = 2) -> str:
    """'03- Read the Room.mp4'. Zero-padded on purpose: with plain '1- 2- 3-',
    a phone's file list sorts '10-' before '2-' and the show is out of order."""
    fn = job.get("filename") or "file"
    if not n:
        return fn
    stem, dot, ext = fn.rpartition(".")
    # drop the yt-dlp " [videoid]" tail and the "| Show | Channel" boilerplate:
    # the clip's own title is what you read in a file list
    clean = re.sub(r"\s*\[[\w-]{6,}\]$", "", stem if dot else fn)
    clean = (job.get("title") or clean).split("|")[0].strip() or clean
    clean = re.sub(r'[\\/:*?"<>]+', "", clean)[:90].strip()
    return f"{str(n).zfill(width)}- {clean}.{ext if dot else 'mp4'}"


# ------------------------------------------------------------------ burn ---
# Captions are kept as a sidecar track in the library so the file itself stays
# clean. When a download is wanted with the text burned in, this renders a
# cached copy once and serves it. Nothing is baked in place any more.
BURN: dict[str, dict] = {}
BURN_GROWTH = 1.6        # a render at crf 20 lands at ~1-1.6x the original's size


def burn_path(jid: str) -> Path:
    return job_dir(jid) / f".burn-{jid}.mp4"


def burn_fresh(job: dict) -> bool:
    """A rendered copy exists and is newer than the captions it was made
    from. A refetched track makes the old copy stale, not deliverable."""
    if not job.get("subs"):
        return False
    try:
        return (burn_path(job["id"]).stat().st_mtime
                >= (job_dir(job["id"]) / job["subs"]).stat().st_mtime)
    except OSError:
        return False


def burn_cache() -> list[tuple[float, int, Path]]:
    """Every rendered copy on disk, least recently used first. mtime is the
    recency: a render sets it and every save of the copy bumps it."""
    out = []
    for p in TEMP_DIR.glob("*/.burn-*.mp4"):
        if p.name.endswith(".part.mp4"):
            continue
        try:
            st = p.stat()
        except OSError:
            continue
        out.append((st.st_mtime, st.st_size, p))
    out.sort(key=lambda e: e[0])
    return out


def trim_burn_cache(need: int = 0) -> bool:
    """Drop the least recently used rendered copies until `need` more bytes
    fit both the copies' own budget and the disk's free floor. Only these
    copies are ever removed here, never a video. True if `need` fits."""
    budget = int(BURN_CACHE_GB * 1024**3)
    floor = int(MIN_FREE_GB * 1024**3)
    entries = burn_cache()
    used = sum(e[1] for e in entries)
    busy = set(STREAMING) | {j for j, s in BURN.items() if s.get("state") == "running"}

    def fits() -> bool:
        return used + need <= budget and shutil.disk_usage(TEMP_DIR).free - need >= floor

    for _m, size, p in entries:
        if fits():
            break
        jid = p.parent.name
        if jid in busy:
            continue                  # being saved or re-rendered right now
        try:
            p.unlink()
        except OSError:
            continue
        used -= size
        BURN.pop(jid, None)
        print(f"[burn] dropped the subtitled copy of {jid} "
              f"({size / 1024**3:.1f} GB) to stay in budget", flush=True)
    return fits()


@app.post("/api/jobs/{jid}/burn")
async def burn_start(jid: str):
    job = JOBS.get(jid)
    if not job or job.get("status") != "done" or not job.get("filename") or not job.get("subs"):
        return JSONResponse({"state": "error", "error": "no file or no captions"}, status_code=404)
    if not str(job["filename"]).lower().endswith(".mp4"):
        return JSONResponse({"state": "error", "error": "only mp4 can be burned"}, status_code=400)
    d = job_dir(jid)
    video, vtt = d / job["filename"], d / job["subs"]
    if not video.exists() or not vtt.exists():
        return JSONResponse({"state": "error", "error": "file or captions missing"}, status_code=410)
    out = burn_path(jid)
    if burn_fresh(job):
        BURN[jid] = {"state": "done", "at": time.time()}
        return BURN[jid]
    cur = BURN.get(jid)
    if cur and cur.get("state") == "running":
        return cur                     # already rendering, maybe ahead of time
    # A render needs room for a full second copy of the video. Failing here
    # beats failing 25 minutes later with the disk full. Older rendered
    # copies make way first; they can always be rendered again.
    try:
        trim_burn_cache(int(video.stat().st_size * BURN_GROWTH))
        if shutil.disk_usage(d).free < video.stat().st_size + 2 * 1024**3:
            return JSONResponse({"state": "error",
                                 "error": "not enough free space to render"},
                                status_code=507)
    except OSError:
        pass
    BURN[jid] = {"state": "running", "started": time.time()}
    asyncio.create_task(_burn_run(jid, d, video.name, vtt.name, out,
                                  float(job.get("duration") or 0)))
    return BURN[jid]


@app.get("/api/jobs/{jid}/burn")
async def burn_state(jid: str):
    st = dict(BURN.get(jid, {"state": "idle"}))
    job = JOBS.get(jid)
    st["ready"] = bool(job) and burn_fresh(job)
    return st


async def _burn_run(jid: str, d, video_name: str, vtt_name: str, out,
                    duration: float = 0.0, nice: int = 0) -> None:
    ffmpeg = str(Path(FFMPEG_DIR) / "ffmpeg")
    # the subtitles= filter parses its argument (':' ',' "'" are syntax), so it
    # only ever sees a fixed, safe name: a copy of the track
    sub_copy = Path(d) / f".burn-{jid}.vtt"
    try:
        shutil.copyfile(Path(d) / vtt_name, sub_copy)
    except OSError as exc:
        BURN[jid] = {"state": "error", "error": f"captions unreadable: {exc}"[:200]}
        return
    vtt_name = sub_copy.name
    style = "BorderStyle=1,Outline=1.2,Shadow=3,BackColour=&H99000000,MarginV=28,FontSize=20"
    # -progress on stdout: a 1080p60 hour-long clip takes tens of minutes, and a
    # phone that only sees a rising seconds counter gives up. stderr goes to a
    # file so the two streams never block each other.
    cmd = [ffmpeg, "-hide_banner", "-loglevel", "error", "-progress", "pipe:1",
           "-nostats", "-y", "-i", video_name,
           "-vf", f"subtitles={vtt_name}:force_style='{style}'",
           "-c:v", "libx264", "-preset", "veryfast", "-crf", "20", "-c:a", "copy",
           out.name]
    if nice:
        # an ahead-of-time render only gets the CPU nothing else wants: a
        # render someone is waiting on, or a download, always comes first
        cmd = ["nice", "-n", str(nice)] + cmd
    tmp = out.with_suffix(".part.mp4")
    errf = out.with_suffix(".err.log")
    try:
        with errf.open("wb") as eh:
            proc = await asyncio.create_subprocess_exec(
                *[c if c != out.name else tmp.name for c in cmd],
                cwd=str(d), stdout=asyncio.subprocess.PIPE, stderr=eh)

            async def pump():
                while True:
                    line = await proc.stdout.readline()
                    if not line:
                        break
                    key, _, val = line.decode("utf-8", "replace").strip().partition("=")
                    # only out_time_us: ffmpeg's out_time_ms is ALSO in
                    # microseconds despite its name, and reading it as ms put
                    # every render at 99% within seconds of starting
                    if key != "out_time_us":
                        continue
                    try:
                        secs = int(val) / 1_000_000
                    except ValueError:
                        continue
                    if duration > 0:
                        BURN[jid]["pct"] = round(min(99.0, secs / duration * 100), 1)

            watcher = asyncio.create_task(pump())
            await proc.wait()
            await watcher
        if proc.returncode != 0:
            raise RuntimeError(errf.read_text("utf-8", "replace")[-300:] or "ffmpeg failed")
        tmp.replace(out)
        BURN[jid] = {"state": "done", "at": time.time(), "pct": 100}
        print(f"[burn] {jid} ok", flush=True)
    except Exception as exc:
        BURN[jid] = {"state": "error", "error": str(exc)[:200]}
        print(f"[burn] {jid} failed: {exc}", flush=True)
    finally:
        tmp.unlink(missing_ok=True)
        errf.unlink(missing_ok=True)
        sub_copy.unlink(missing_ok=True)


# ---------------------------------------------------------- ahead of time ---
# A render is a full re-encode, tens of minutes for a long video on a small host.
# So each NEW download gets its subtitled copy rendered in the background,
# one at a time at the lowest CPU priority, and "save with subtitles" is
# instant when it is wanted. Only downloads finished after this first ran
# count, and only for a few days: the existing library is never queued.
# The state file remembers which caption track was rendered, so a copy the
# budget later drops is not rendered again and again.
PREBURN_STATE = DB_PATH.parent / "preburn.json"
PREBURN_WINDOW_S = 3 * 86400
_PREBURN: dict = {"since": 0.0, "done": {}}    # done: jid -> captions mtime rendered
_PREBURN_FAILED: dict[str, float] = {}         # jid -> captions mtime that failed
_PREBURN_DEFER: dict[str, float] = {}          # jid -> not before (no room)
_preburn_kick: "asyncio.Event | None" = None


def kick_preburn() -> None:
    if _preburn_kick is not None:
        _preburn_kick.set()


def _preburn_load() -> None:
    try:
        d = json.loads(PREBURN_STATE.read_text("utf-8"))
    except (OSError, ValueError):
        d = {}
    _PREBURN["since"] = float(d.get("since") or time.time())
    _PREBURN["done"] = {k: float(v) for k, v in (d.get("done") or {}).items()}
    _preburn_save()


def _preburn_save() -> None:
    _PREBURN["done"] = {k: v for k, v in _PREBURN["done"].items() if k in JOBS}
    try:
        tmp = PREBURN_STATE.with_suffix(".tmp")
        tmp.write_text(json.dumps(_PREBURN), "utf-8")
        os.replace(tmp, PREBURN_STATE)
    except OSError as exc:
        print(f"[preburn] could not save state: {exc}", flush=True)


def _preburn_target(j: dict) -> "float | None":
    """The captions mtime to render for, or None if this job needs nothing."""
    if j.get("status") != "done" or not j.get("subs") or not j.get("filename"):
        return None
    if not str(j["filename"]).lower().endswith(".mp4"):
        return None
    fin = j.get("finished_at") or 0
    if fin < _PREBURN["since"] or time.time() - fin > PREBURN_WINDOW_S:
        return None
    try:
        m = (job_dir(j["id"]) / j["subs"]).stat().st_mtime
        if not (job_dir(j["id"]) / j["filename"]).exists():
            return None
    except OSError:
        return None
    if _PREBURN["done"].get(j["id"]) == m or _PREBURN_FAILED.get(j["id"]) == m:
        return None
    if burn_fresh(j):
        return None
    return m


async def _preburn_wait(timeout: float) -> None:
    try:
        await asyncio.wait_for(_preburn_kick.wait(), timeout)
    except asyncio.TimeoutError:
        pass
    _preburn_kick.clear()


async def preburn_worker() -> None:
    global _preburn_kick
    _preburn_kick = asyncio.Event()
    _preburn_load()
    await asyncio.sleep(30)              # let startup and the embed pass settle
    while True:
        try:
            trim_burn_cache()            # hold the budget even with this off
            if not PREBURN:
                await _preburn_wait(600)
                continue
            now = time.time()
            todo = [j for j in JOBS.values()
                    if _PREBURN_DEFER.get(j["id"], 0) <= now
                    and j["id"] not in EMBEDDING           # mid-rewrite of the source
                    and BURN.get(j["id"], {}).get("state") != "running"
                    and _preburn_target(j) is not None]
            if not todo:
                await _preburn_wait(600)
                continue
            todo.sort(key=lambda j: -(j.get("finished_at") or 0))
            j = todo[0]
            jid, m = j["id"], _preburn_target(j)
            d = job_dir(jid)
            video = d / j["filename"]
            if not trim_burn_cache(int(video.stat().st_size * BURN_GROWTH)):
                _PREBURN_DEFER[jid] = now + 3600
                print(f"[preburn] {jid}: no room within the budget, retry in 1h", flush=True)
                continue
            print(f"[preburn] {jid}: rendering {(j.get('title') or '')[:50]}", flush=True)
            BURN[jid] = {"state": "running", "started": time.time()}
            await _burn_run(jid, d, video.name, j["subs"], burn_path(jid),
                            float(j.get("duration") or 0), nice=19)
            if BURN.get(jid, {}).get("state") == "done":
                _PREBURN["done"][jid] = m
                _preburn_save()
            else:
                _PREBURN_FAILED[jid] = m
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            print(f"[preburn] worker error: {exc}", flush=True)
            await asyncio.sleep(60)


@app.get("/api/jobs/{jid}/file")
async def download(jid: str, request: Request, n: int | None = None, of: int | None = None,
                   subs: str | None = None):
    job = JOBS.get(jid)
    if not job or job["status"] != "done" or not job.get("filename"):
        # never JSON here: the browser follows this via <a download> and would
        # silently save the error body as a file instead of showing it
        return file_error("There is no file for that job.",
                          "It may have failed, been cancelled, or already been "
                          "collected.", 404)
    path = job_dir(jid) / job["filename"]
    if not path.exists():
        job.update(status="evicted", error="file is no longer on the server")
        persist(job); broadcast(job)
        return file_error("That file is no longer on the server.",
                          "It was evicted to make room for newer downloads. "
                          "Queue it again to fetch a fresh copy.", 410)
    if subs == "burn":
        if not burn_fresh(job):
            return JSONResponse({"state": "error", "error": "not rendered yet"}, status_code=409)
        path = burn_path(jid)
        try:
            os.utime(path)             # saved now: the last copy the budget drops
        except OSError:
            pass
    STREAMING[jid] = time.time()

    def after_send() -> None:
        # the file stays: this is a library, not a one-shot handoff. Delivery
        # only bumps its recency, which is what keeps it alive under eviction.
        STREAMING.pop(jid, None)
        job["delivered_count"] = (job.get("delivered_count") or 0) + 1
        job["delivered_at"] = job["last_access"] = time.time()
        reco_outcome(job, "liked")
        persist(job); broadcast(job)
        mark_saved(job, device)

    device = device_of(request)
    return FileResponse(
        path,
        filename=numbered_name(job, n, max(2, len(str(of or 0)))).replace(
            ".mp4", " (subtitles).mp4") if subs == "burn" else numbered_name(
            job, n, max(2, len(str(of or 0)))),
        media_type="application/octet-stream",
        background=BackgroundTask(after_send),
    )


def file_error(headline: str, detail: str, code: int) -> HTMLResponse:
    return HTMLResponse(f"""<!doctype html><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Larder</title>
<body style="background:#0a0b09;color:#fbfbed;font:15px/1.6 system-ui,sans-serif;
             display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px">
  <div style="max-width:420px;padding:28px;border:1px solid #2e3027;border-radius:12px;
              background:#111310">
    <div style="font-size:17px;font-weight:600;margin-bottom:8px">{headline}</div>
    <div style="color:#8a8a6f;margin-bottom:18px">{detail}</div>
    <a href="/" style="color:#c7c6ac;text-decoration:none">&larr; Back to Larder</a>
  </div>
</body>""", status_code=code)


@app.get("/api/events")
async def events(request: Request):
    queue: asyncio.Queue = asyncio.Queue(maxsize=256)
    LISTENERS.add(queue)

    async def stream():
        try:
            snapshot = sorted(JOBS.values(), key=lambda j: j["created_at"], reverse=True)
            yield f"data: {json.dumps({'type': 'snapshot', 'jobs': [public(j) for j in snapshot]})}\n\n"
            while True:
                if await request.is_disconnected():
                    break
                try:
                    payload = await asyncio.wait_for(queue.get(), timeout=15)
                    yield f"data: {payload}\n\n"
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
        finally:
            LISTENERS.discard(queue)

    return StreamingResponse(stream(), media_type="text/event-stream", headers={
        "Cache-Control": "no-cache", "X-Accel-Buffering": "no",
    })


# ---------------------------------------------------------- settings api --
SAVED: dict[str, object] = {}       # key -> value saved on the page (display units)
BASE: dict[str, object] = {}        # key -> env or built-in value, captured at import
SETTINGS_VERSION = {"n": 0}


def _get_glob(name: str):
    if name.startswith("reco."):
        return getattr(reco, name[5:])
    return globals()[name]


def _set_glob(name: str, value) -> None:
    if name.startswith("reco."):
        setattr(reco, name[5:], value)
    else:
        globals()[name] = value


def _display(spec: dict, raw):
    """Global -> what the page shows (RECO_MIN_SECONDS is shown in minutes)."""
    return raw // spec["scale"] if spec.get("scale") and isinstance(raw, int) else raw


for _spec in SETTINGS:
    BASE[_spec["key"]] = _display(_spec, _get_glob(_spec["glob"]))


def coerce_setting(spec: dict, raw):
    """Validate one value from the page. Raises ValueError with a sentence the
    page can show next to the field."""
    kind = spec["kind"]
    if kind == "bool":
        if isinstance(raw, bool):
            return raw
        raise ValueError("must be on or off")
    if kind in ("int", "float"):
        try:
            v = float(str(raw).strip())
        except ValueError:
            raise ValueError("must be a number")
        if kind == "int":
            if v != int(v):
                raise ValueError("must be a whole number")
            v = int(v)
        if v < spec.get("min", float("-inf")) or v > spec.get("max", float("inf")):
            raise ValueError(f"must be between {spec['min']:g} and {spec['max']:g}")
        return v
    if kind == "choice":
        allowed = [c[0] for c in spec["choices"]]
        try:
            v = type(allowed[0])(raw)
        except (TypeError, ValueError):
            raise ValueError("not one of the options")
        if v not in allowed:
            raise ValueError("not one of the options")
        return v
    if kind == "lines":
        items = raw if isinstance(raw, list) else str(raw or "").splitlines()
        out: list[str] = []
        for it in items:
            t = re.sub(r"\s+", " ", str(it)).strip()
            if not t:
                continue
            if len(t) > 80:
                raise ValueError(f"keep each line under 80 characters: {t[:24]}...")
            if t.lower() not in {o.lower() for o in out}:
                out.append(t)
        if len(out) > spec.get("limit", 12):
            raise ValueError(f"at most {spec.get('limit', 12)} lines")
        return out
    v = str(raw if raw is not None else "").strip()
    if kind == "time":
        m = re.fullmatch(r"(\d{1,2}):(\d{2})", v)
        if not m or int(m[1]) > 23 or int(m[2]) > 59:
            raise ValueError("use HH:MM, 24-hour")
        return f"{int(m[1]):02d}:{m[2]}"
    if kind == "tz":
        try:
            zoneinfo.ZoneInfo(v)
        except Exception:
            raise ValueError("not a known timezone, e.g. Europe/London")
        return v
    if kind == "url":
        ai_url_check(v)
        return v.rstrip("/")
    if kind in ("model", "text"):
        if not v or len(v) > 200:
            raise ValueError("must be 1 to 200 characters")
        return v
    if kind == "secret":
        if len(v) > 500:
            raise ValueError("too long")
        return v
    raise ValueError("unknown setting type")


def cross_check(vals: dict, changed: set[str]) -> dict:
    """Rules between settings, on the values they would have after saving.
    Returns {key: message} for the fields being changed that break a rule, so
    lowering the library cap under the live cap flags the cap you just typed."""
    v = vals
    total_gb = shutil.disk_usage(TEMP_DIR).total / 1024**3
    rules = [
        (v["library_max_gb"] > total_gb,
         {"library_max_gb": f"this disk only holds {total_gb:.0f} GB"}),
        (v["min_free_gb"] >= total_gb,
         {"min_free_gb": f"must be less than the disk ({total_gb:.0f} GB)"}),
        (v["live_max_gb"] > v["library_max_gb"],
         {"live_max_gb": f"cannot be more than the library cap ({v['library_max_gb']:g} GB)",
          "library_max_gb": f"the live recording cap is {v['live_max_gb']:g} GB; lower that first"}),
        (v["reco_max_gb"] > v["library_max_gb"],
         {"reco_max_gb": f"cannot be more than the library cap ({v['library_max_gb']:g} GB)",
          "library_max_gb": f"the recommender budget is {v['reco_max_gb']:g} GB; lower that first"}),
        (v["reco_auto_picks"] > v["reco_items"],
         {"reco_auto_picks": f"cannot be more than suggestions per run ({v['reco_items']})",
          "reco_items": f"auto-downloads per run is {v['reco_auto_picks']}; lower that first"}),
    ]
    bad: dict = {}
    for broken, msgs in rules:
        if broken:
            for key, msg in msgs.items():
                if key in changed:
                    bad.setdefault(key, msg)
    return bad


def current_values() -> dict:
    return {s["key"]: _display(s, _get_glob(s["glob"])) for s in SETTINGS}


def apply_settings(changed: set[str]) -> None:
    """Rebind the globals for `changed`, then run the hooks for the settings
    that are not simply read at call time."""
    for key in changed:
        spec = SETTING[key]
        v = SAVED.get(key, BASE[key])
        if spec.get("scale"):
            v = int(v) * spec["scale"]
        _set_glob(spec["glob"], v)
    if "max_concurrent" in changed and QUEUE is not None:
        resize_workers()
    if changed & {"embed_url", "embed_model", "api_key"}:
        _embed_probe["t"] = 0.0          # probe the new server on the next stats call
    if changed & {"llm_url", "llm_model", "embed_url", "embed_model", "api_key"}:
        _HEALTH["t"] = 0.0
    if "embed_subs" in changed and EMBED_SUBS:
        kick_embed()
    if changed & {"preburn", "burn_cache_gb"}:
        kick_preburn()
    if changed & {"library_max_gb", "min_free_gb"}:
        enforce_library()                # a smaller cap applies now, not in 30 min


def load_settings() -> None:
    SAVED.clear()
    for r in db().execute("SELECT key, value FROM settings"):
        if r["key"] == "_version":
            SETTINGS_VERSION["n"] = int(r["value"])
            continue
        spec = SETTING.get(r["key"])
        if not spec:
            continue                     # a setting that no longer exists
        try:
            SAVED[r["key"]] = coerce_setting(spec, json.loads(r["value"]))
        except (ValueError, json.JSONDecodeError) as exc:
            print(f"[settings] ignoring saved {r['key']}: {exc}", flush=True)
    apply_settings({k for k in SAVED})


def _shown(spec: dict, v) -> str:
    if spec["kind"] == "secret":
        return "set" if v else "not set"
    if spec["kind"] == "bool":
        return "on" if v else "off"
    if spec["kind"] == "choice":
        return dict(spec["choices"]).get(v, str(v))
    if spec["kind"] == "lines":
        return ", ".join(v) if v else "none"
    return f"{v:g} {spec.get('unit', '')}".strip() if isinstance(v, (int, float)) else str(v)


def settings_payload() -> dict:
    groups = []
    for gkey, title in SETTING_GROUPS:
        rows = []
        for s in SETTINGS:
            if s["group"] != gkey:
                continue
            v = _display(s, _get_glob(s["glob"]))
            row = {k: s[k] for k in ("key", "label", "kind", "unit", "help", "min",
                                     "max", "choices", "danger", "of", "limit") if k in s}
            row["value"] = bool(v) if s["kind"] == "secret" else v   # never the key itself
            row["base"] = bool(BASE[s["key"]]) if s["kind"] == "secret" else BASE[s["key"]]
            row["source"] = ("saved" if s["key"] in SAVED
                             else "env" if os.environ.get(s["env"]) else "default")
            rows.append(row)
        groups.append({"key": gkey, "title": title, "settings": rows})
    du = shutil.disk_usage(TEMP_DIR)
    log = [dict(r) for r in db().execute(
        "SELECT at, key, old, new FROM settings_log ORDER BY id DESC LIMIT 30")]
    for e in log:
        e["label"] = SETTING[e["key"]]["label"] if e["key"] in SETTING else e["key"]
    return {
        "version": SETTINGS_VERSION["n"],
        "groups": groups,
        "info": {
            "library_bytes": library_bytes(),
            "library_count": len(library_entries()),
            "disk_total": du.total, "disk_free": du.free,
            "running": len(BUSY),
            "next_run": next_reco_run(time.time()) if RECO_ENABLED else None,
            "downloads_dir": str(TEMP_DIR), "db_path": str(DB_PATH),
            "db_bytes": DB_PATH.stat().st_size if DB_PATH.exists() else 0,
            "backups": list_backups(),
        },
        "log": log,
    }


def eviction_preview(cap_gb: float, floor_gb: float) -> dict:
    """What make_room would delete under these limits, without deleting it.
    Mirrors make_room: the same protected set, the same refusal when no amount
    of evicting can satisfy the limits (then it deletes nothing)."""
    cap, floor = int(cap_gb * 1024**3), int(floor_gb * 1024**3)
    now = time.time()
    live = {k for k, t in STREAMING.items() if now - t < 6 * 3600} | EMBEDDING
    candidates = [j for j in library_entries() if j["id"] not in live]
    evictable = sum(j.get("filesize") or 0 for j in candidates)
    lib = library_bytes()
    free = shutil.disk_usage(TEMP_DIR).free
    if lib - evictable > cap or free + evictable < floor:
        return {"feasible": False, "remove": [], "bytes": 0}
    order, out, freed = eviction_order(candidates), [], 0
    while order and (lib - freed > cap or free + freed < floor):
        j = order.pop(0)
        out.append({"id": j["id"], "title": j.get("title"), "size": j.get("filesize") or 0})
        freed += j.get("filesize") or 0
    return {"feasible": True, "remove": out, "bytes": freed}


@app.get("/api/settings")
async def settings_get():
    return settings_payload()


@app.put("/api/settings")
async def settings_put(body: dict):
    """Save some settings. `values` maps key -> new value, or null to go back
    to the env/default. `version` must match what the page loaded, so a phone
    and a PC editing at once cannot silently overwrite each other. A change
    that would delete videos needs `confirm: true` after the page has shown
    what goes."""
    if body.get("version") != SETTINGS_VERSION["n"]:
        return JSONResponse({"detail": "Settings changed on another device. Reloaded.",
                             "conflict": True, "current": settings_payload()}, 409)
    values = body.get("values") or {}
    errors, clean, resets = {}, {}, set()
    for key, raw in values.items():
        spec = SETTING.get(key)
        if not spec:
            errors[key] = "unknown setting"
        elif raw is None:
            resets.add(key)
        elif spec["kind"] == "secret" and raw == "" and key not in SAVED and not BASE[key]:
            continue                     # clearing a key that was never set
        else:
            try:
                clean[key] = coerce_setting(spec, raw)
            except ValueError as exc:
                errors[key] = str(exc)
    after = current_values()
    after.update({k: BASE[k] for k in resets})
    after.update(clean)
    errors.update(cross_check(after, set(clean) | resets))
    if errors:
        return JSONResponse({"detail": "Some values need fixing.", "errors": errors}, 422)

    if (after["library_max_gb"] < LIBRARY_MAX_GB or after["min_free_gb"] > MIN_FREE_GB) \
            and not body.get("confirm"):
        pv = eviction_preview(after["library_max_gb"], after["min_free_gb"])
        if pv["remove"] or not pv["feasible"]:
            return JSONResponse({"detail": "confirm", "needs_confirm": True, "preview": pv}, 409)

    now_vals = current_values()
    changed = set()
    for key in resets | set(clean):
        spec = SETTING[key]
        old = now_vals[key]
        if key in resets:
            if key not in SAVED:
                continue
            SAVED.pop(key)
            db().execute("DELETE FROM settings WHERE key=?", (key,))
            new = BASE[key]
        else:
            new = clean[key]
            if key in SAVED and SAVED[key] == new:
                continue
            SAVED[key] = new
            db().execute("INSERT INTO settings (key, value, updated_at) VALUES (?,?,?) "
                         "ON CONFLICT(key) DO UPDATE SET value=excluded.value, "
                         "updated_at=excluded.updated_at", (key, json.dumps(new), time.time()))
        changed.add(key)
        db().execute("INSERT INTO settings_log (at, key, old, new) VALUES (?,?,?,?)",
                     (time.time(), key, _shown(spec, old), _shown(spec, new)))
    if changed:
        SETTINGS_VERSION["n"] += 1
        db().execute("INSERT INTO settings (key, value, updated_at) VALUES ('_version',?,?) "
                     "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                     (str(SETTINGS_VERSION["n"]), time.time()))
        db().execute("DELETE FROM settings_log WHERE id NOT IN "
                     "(SELECT id FROM settings_log ORDER BY id DESC LIMIT 200)")
        db().commit()
        apply_settings(changed)
    return settings_payload()


@app.post("/api/settings/preview")
async def settings_preview(body: dict):
    try:
        cap = coerce_setting(SETTING["library_max_gb"], body.get("library_max_gb", LIBRARY_MAX_GB))
        floor = coerce_setting(SETTING["min_free_gb"], body.get("min_free_gb", MIN_FREE_GB))
    except ValueError as exc:
        raise HTTPException(422, str(exc))
    return eviction_preview(cap, floor)


# ------------------------------------------------------- ai server checks --
def ai_url_check(url: str) -> None:
    """The admin points this server at an AI box, usually on the LAN, so
    private addresses are the normal case and stay allowed. Refused: anything
    not http(s), and link-local (cloud metadata lives at 169.254.169.254)."""
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise ValueError("must be an http:// or https:// address")
    try:
        infos = socket.getaddrinfo(p.hostname, p.port or 80)
    except socket.gaierror:
        raise ValueError(f"cannot resolve {p.hostname}")
    for info in infos:
        ip = ipaddress.ip_address(info[4][0])
        if ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise ValueError(f"refusing {ip}")


def _get_json(url: str, timeout: float = 4, auth: bool = False):
    headers = {"User-Agent": "Larder"}
    if auth and reco.API_KEY:
        headers["Authorization"] = f"Bearer {reco.API_KEY}"
    with urllib.request.urlopen(urllib.request.Request(url, headers=headers),
                                timeout=timeout) as r:
        return json.load(r)


def ai_models(base_url: str, key: str | None = None) -> list[str]:
    """Model ids an OpenAI-compatible server offers. Only the ids come back to
    the page, never the response body, so this cannot be used to read pages
    off the network."""
    headers = {"User-Agent": "Larder"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(base_url.rstrip("/") + "/models", headers=headers)
    with urllib.request.urlopen(req, timeout=5) as r:
        data = json.load(r)
    return sorted({str(m.get("id")) for m in (data.get("data") or [])
                   if isinstance(m, dict) and m.get("id")})


@app.post("/api/settings/test-ai")
async def settings_test_ai(body: dict):
    url = str(body.get("url") or "").strip()
    try:
        ai_url_check(url)
    except ValueError as exc:
        return {"ok": False, "error": str(exc)}
    key = body.get("api_key")
    if not key and url.rstrip("/") in {LLM_BASE_URL.rstrip("/"), EMBED_URL.rstrip("/")}:
        key = reco.API_KEY        # the stored key only ever goes to a saved server
    try:
        models = await asyncio.to_thread(ai_models, url, key or "")
    except urllib.error.HTTPError as exc:
        return {"ok": False, "error": f"the server answered {exc.code}"
                + (" (check the API key)" if exc.code in (401, 403) else "")}
    except Exception as exc:
        return {"ok": False, "error": f"no answer ({type(exc).__name__})"}
    return {"ok": True, "models": models}


# ---------------------------------------------------------------- health --
_HEALTH: dict = {"t": 0.0, "data": None}


async def _cmd_version(*cmd: str, timeout: float = 30) -> str:
    proc = await asyncio.create_subprocess_exec(
        *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
    try:
        out, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except asyncio.TimeoutError:
        proc.kill()
        raise
    return out.decode("utf-8", "replace").strip().splitlines()[0]


# The standalone yt-dlp unpacks itself on every start: about 2 s warm, up to
# 45 s on a host short of CPU. Its version only changes
# with the binary, so it is looked up once per binary in the background.
_YTDLP_VER: dict = {"key": None, "v": None, "task": None}


async def _ytdlp_version_refresh(key) -> None:
    try:
        _YTDLP_VER.update(key=key, v=await _cmd_version(YTDLP, "--version", timeout=180))
    except Exception:
        pass


def ytdlp_version() -> str | None:
    try:
        key = os.stat(YTDLP).st_mtime_ns
    except OSError:
        return None
    t = _YTDLP_VER["task"]
    if _YTDLP_VER["key"] != key and not (t and not t.done()):
        _YTDLP_VER["task"] = asyncio.create_task(_ytdlp_version_refresh(key))
    return _YTDLP_VER["v"] if _YTDLP_VER["key"] == key else None


async def health_snapshot() -> list[dict]:
    """The moving parts a download depends on, one line each. Cached a
    minute: the page asks on open, and none of this changes by the second."""
    if _HEALTH["data"] and time.time() - _HEALTH["t"] < 60:
        return _HEALTH["data"]

    async def check(name: str, coro, hint: str = "") -> dict:
        try:
            ok, detail = await coro
        except Exception as exc:
            ok, detail = False, f"{type(exc).__name__}"
        return {"name": name, "ok": ok, "detail": detail, "hint": hint if ok is False else ""}

    async def ytdlp():
        if not os.path.exists(YTDLP):
            return False, "not found"
        v = ytdlp_version()
        return (True, v) if v else (None, "checking")

    async def deno():
        exe = shutil.which("deno")
        if not exe:
            return False, "not installed"
        return True, (await _cmd_version(exe, "--version")).split("(")[0].strip()

    async def ffmpeg():
        line = await _cmd_version(str(Path(FFMPEG_DIR) / "ffmpeg"), "-version")
        return True, line.split(" Copyright")[0].replace("ffmpeg version ", "")

    async def pot():
        d = await asyncio.to_thread(_get_json, POT_PROVIDER.rstrip("/") + "/ping")
        return True, f"version {d.get('version', '?')}"

    async def model_on(url: str, model: str):
        if not model and not (RECO_ENABLED or LEARN_ENABLED):
            return "off", "optional, not set up"     # nothing to complain about
        ids = await asyncio.to_thread(ai_models, url, reco.API_KEY or None)
        if model and model not in ids:
            return False, f"reachable, but {model} is not loaded"
        return True, model or f"{len(ids)} models"

    out = await asyncio.gather(
        check("yt-dlp", ytdlp(), "downloads cannot start"),
        check("JavaScript runtime (deno)", deno(), "YouTube throttles downloads without it"),
        check("ffmpeg", ffmpeg(), "merging and captions fail"),
        check("Anti-bot token service", pot(),
              "YouTube may answer 'confirm you are not a bot'"),
        check("AI chat", model_on(LLM_BASE_URL, LLM_MODEL),
              "nightly picks fall back to plain recency"),
        check("AI embeddings", model_on(EMBED_URL, reco.EMBED_MODEL),
              "picks skip the similarity pre-filter"),
    )
    # a check still running is not cached, so the page's next poll gets it
    _HEALTH.update(t=0.0 if any(c["ok"] is None for c in out) else time.time(), data=list(out))
    return _HEALTH["data"]


@app.get("/api/health")
async def health(fresh: int = 0):
    if fresh:
        _HEALTH["t"] = 0.0
    return {"checks": await health_snapshot(), "at": _HEALTH["t"]}


# --------------------------------------------------------------- backups --
# The database holds what cannot be downloaded again: ratings, series, playlists,
# preferences, what the recommender has learned. Videos can always be fetched again.
BACKUP_DIR = DB_PATH.parent / "backups"
BACKUP_KEEP = 7
_BACKUP_NAME = re.compile(r"^(auto|manual)-\d{8}-\d{4}\.db$")


def make_backup(name: str) -> Path:
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    target = BACKUP_DIR / name
    tmp = BACKUP_DIR / (name + ".part")
    try:
        dst = sqlite3.connect(tmp)
        try:
            db().backup(dst)           # consistent copy even while the app writes
            ok = dst.execute("PRAGMA quick_check").fetchone()[0] == "ok"
        finally:
            dst.close()
        # a half-written copy must never take a slot in the rotation
        if not ok or tmp.stat().st_size == 0:
            raise RuntimeError("backup copy failed its integrity check")
        os.replace(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)
    return target


def list_backups() -> list[dict]:
    if not BACKUP_DIR.exists():
        return []
    rows = [{"name": p.name, "bytes": p.stat().st_size, "at": p.stat().st_mtime}
            for p in BACKUP_DIR.iterdir() if _BACKUP_NAME.match(p.name)]
    return sorted(rows, key=lambda r: -r["at"])


async def backup_loop() -> None:
    """One automatic backup a day, the newest seven kept."""
    await asyncio.sleep(60)
    while True:
        try:
            autos = [b for b in list_backups()
                     if b["name"].startswith("auto-") and b["bytes"] > 0]
            if not autos or time.time() - autos[0]["at"] > 23 * 3600:
                make_backup(time.strftime("auto-%Y%m%d-%H%M.db"))
                for old in [b for b in list_backups() if b["name"].startswith("auto-")][BACKUP_KEEP:]:
                    (BACKUP_DIR / old["name"]).unlink(missing_ok=True)
        except Exception as exc:
            print(f"[backup] failed: {type(exc).__name__}: {exc}", flush=True)
        await asyncio.sleep(3600)


@app.post("/api/admin/backup")
async def backup_now():
    p = make_backup(time.strftime("manual-%Y%m%d-%H%M.db"))
    return {"name": p.name, "backups": list_backups()}


@app.get("/api/admin/backups/{name}")
async def backup_file(name: str):
    if not _BACKUP_NAME.match(name) or not (BACKUP_DIR / name).exists():
        raise HTTPException(404, "no such backup")
    return FileResponse(BACKUP_DIR / name, media_type="application/vnd.sqlite3",
                        filename=f"larder-{name}")


# ------------------------------------------------------------------ auth --
# One admin, one password, cookie sessions. Every request that changes
# something needs a session (see require_admin); so does reading the library
# unless YTDL_AUTH_READS is off. Saved media keeps playing offline either way:
# the service worker serves it from the device.
SESSION_COOKIE = "ytdl_session"
SESSION_DAYS = 180
PASS_MIN = 10
_LOGIN_TRIES: dict[str, list[float]] = {}


def hash_password(pw: str) -> str:
    salt = secrets.token_bytes(16)
    dk = hashlib.scrypt(pw.encode(), salt=salt, n=2**14, r=8, p=1)
    return f"scrypt${salt.hex()}${dk.hex()}"


def check_password(pw: str, stored: str) -> bool:
    try:
        _, salt, want = stored.split("$")
        dk = hashlib.scrypt(pw.encode(), salt=bytes.fromhex(salt), n=2**14, r=8, p=1)
    except (ValueError, TypeError):
        return False
    return hmac.compare_digest(dk.hex(), want)


def admin_exists() -> bool:
    return db().execute("SELECT 1 FROM admin WHERE id=1").fetchone() is not None


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def signed_in(request: Request) -> bool:
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        return False
    th = _token_hash(token)
    row = db().execute("SELECT last_seen FROM sessions WHERE token_hash=?", (th,)).fetchone()
    if not row:
        return False
    now = time.time()
    if now - row["last_seen"] > SESSION_DAYS * 86400:
        db().execute("DELETE FROM sessions WHERE token_hash=?", (th,))
        db().commit()
        return False
    if now - row["last_seen"] > 3600:     # sliding expiry, written at most hourly
        db().execute("UPDATE sessions SET last_seen=? WHERE token_hash=?", (now, th))
        db().commit()
    return True


def _start_session(request: Request, response: JSONResponse) -> JSONResponse:
    token = secrets.token_urlsafe(32)
    now = time.time()
    db().execute("INSERT INTO sessions (token_hash, created_at, last_seen, ip, agent) "
                 "VALUES (?,?,?,?,?)",
                 (_token_hash(token), now, now, request.client.host if request.client else "",
                  (request.headers.get("user-agent") or "")[:200]))
    db().commit()
    https = (request.url.scheme == "https"
             or request.headers.get("x-forwarded-proto") == "https")
    response.set_cookie(SESSION_COOKIE, token, max_age=SESSION_DAYS * 86400,
                        httponly=True, samesite="strict", secure=https, path="/")
    return response


def _rate_limited(ip: str) -> bool:
    """Five wrong tries a minute per address. Only failures count, and there
    is no shared bucket, so nobody can lock the owner out by hammering the
    login from elsewhere."""
    now = time.time()
    for k in list(_LOGIN_TRIES):
        _LOGIN_TRIES[k] = [t for t in _LOGIN_TRIES[k] if now - t < 60]
        if not _LOGIN_TRIES[k]:
            del _LOGIN_TRIES[k]
    return len(_LOGIN_TRIES.get(ip, [])) >= 5


def _failed_try(ip: str) -> None:
    _LOGIN_TRIES.setdefault(ip, []).append(time.time())


# First run: setting the password needs a one-time code printed in the
# server log, so whoever reaches a fresh instance first cannot claim it.
_SETUP: dict = {"code": None}
_CODE_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"   # no 0/O, 1/I


def setup_code() -> str:
    if not _SETUP["code"]:
        raw = "".join(secrets.choice(_CODE_ALPHABET) for _ in range(12))
        _SETUP["code"] = f"{raw[:4]}-{raw[4:8]}-{raw[8:]}"
        bar = "=" * 60
        print(f"\n{bar}\n  Larder first run. Setup code: {_SETUP['code']}\n"
              f"  Open the app and enter it with your new password.\n{bar}\n",
              flush=True)
    return _SETUP["code"]


def _norm_code(c: str) -> str:
    return re.sub(r"[^A-Z0-9]", "", str(c or "").upper())


@app.get("/api/auth/me")
async def auth_me(request: Request):
    setup = not admin_exists()
    if setup:
        setup_code()                     # make sure it is in the log to find
    return {"setup_needed": setup, "signed_in": signed_in(request),
            "reads_need_auth": AUTH_READS}


@app.get("/api/health/live")
async def health_live():
    """Liveness for Docker and uptime checks. Says nothing about the library."""
    return {"ok": True}


@app.post("/api/auth/setup")
async def auth_setup(request: Request, body: dict):
    """First run: set the password with the setup code from the server log.
    The CHECK (id = 1) row makes a second, racing setup fail."""
    ip = request.client.host if request.client else "?"
    if admin_exists():
        raise HTTPException(409, "A password is already set. Sign in instead.")
    if _rate_limited(ip):
        raise HTTPException(429, "Too many tries. Wait a minute.")
    if not hmac.compare_digest(_norm_code(body.get("code")), _norm_code(setup_code())):
        _failed_try(ip)
        raise HTTPException(403, "That setup code is not right. It is printed in the "
                                 "server log (docker compose logs larder).")
    pw = str(body.get("password") or "")
    if len(pw) < PASS_MIN:
        raise HTTPException(422, f"Use at least {PASS_MIN} characters.")
    try:
        db().execute("INSERT INTO admin (id, pass_hash, created_at) VALUES (1,?,?)",
                     (hash_password(pw), time.time()))
        db().commit()
    except sqlite3.IntegrityError:
        raise HTTPException(409, "A password is already set. Sign in instead.")
    _SETUP["code"] = None
    return _start_session(request, JSONResponse({"ok": True}))


@app.post("/api/auth/login")
async def auth_login(request: Request, body: dict):
    ip = request.client.host if request.client else "?"
    if _rate_limited(ip):
        raise HTTPException(429, "Too many tries. Wait a minute.")
    row = db().execute("SELECT pass_hash FROM admin WHERE id=1").fetchone()
    if not row:
        raise HTTPException(409, "No password set yet.")
    ok = await asyncio.to_thread(check_password, str(body.get("password") or ""), row["pass_hash"])
    if not ok:
        _failed_try(ip)
        raise HTTPException(401, "Wrong password.")
    return _start_session(request, JSONResponse({"ok": True}))


@app.post("/api/auth/logout")
async def auth_logout(request: Request, body: dict | None = None):
    token = request.cookies.get(SESSION_COOKIE)
    if (body or {}).get("everywhere"):
        db().execute("DELETE FROM sessions")
    elif token:
        db().execute("DELETE FROM sessions WHERE token_hash=?", (_token_hash(token),))
    db().commit()
    res = JSONResponse({"ok": True})
    res.delete_cookie(SESSION_COOKIE, path="/")
    return res


@app.post("/api/auth/password")
async def auth_password(request: Request, body: dict):
    """Change the password. Every other session is signed out."""
    row = db().execute("SELECT pass_hash FROM admin WHERE id=1").fetchone()
    ip = request.client.host if request.client else "?"
    if _rate_limited(ip):
        raise HTTPException(429, "Too many tries. Wait a minute.")
    if not row or not await asyncio.to_thread(
            check_password, str(body.get("current") or ""), row["pass_hash"]):
        _failed_try(ip)
        raise HTTPException(401, "Current password is wrong.")
    new = str(body.get("new") or "")
    if len(new) < PASS_MIN:
        raise HTTPException(422, f"Use at least {PASS_MIN} characters.")
    db().execute("UPDATE admin SET pass_hash=? WHERE id=1", (hash_password(new),))
    keep = _token_hash(request.cookies.get(SESSION_COOKIE, ""))
    db().execute("DELETE FROM sessions WHERE token_hash != ?", (keep,))
    db().commit()
    return {"ok": True}


@app.get("/settings")
async def settings_page():
    version = asset_version()
    html = (STATIC / "settings.html").read_text(encoding="utf-8")
    for name in ("style.css", "settings.js", "settings.css", "auth.js"):
        html = html.replace(f"/static/{name}", f"/static/{name}?v={version}")
    return HTMLResponse(html, headers={"Cache-Control": "no-store"})


app.mount("/static", StaticFiles(directory=STATIC), name="static")


if __name__ == "__main__":
    if sys.argv[1:] == ["reset-admin"]:
        # forgotten password: run inside the container, then set a new one in
        # the browser. Anyone who can run this already owns the box.
        conn = sqlite3.connect(DB_PATH)
        conn.executescript(SCHEMA)
        conn.execute("DELETE FROM admin")
        conn.execute("DELETE FROM sessions")
        conn.commit()
        conn.close()
        if os.geteuid() == 0:            # `docker compose exec` runs as root
            uid, gid = int(os.environ.get("PUID", 1000)), int(os.environ.get("PGID", 1000))
            for f in (DB_PATH, Path(f"{DB_PATH}-wal"), Path(f"{DB_PATH}-shm"),
                      Path(f"{DB_PATH}-journal")):
                if f.is_file() and not f.is_symlink():
                    os.chown(f, uid, gid, follow_symlinks=False)
        print("Admin password removed and everyone signed out. Open the app to "
              "set a new one; the setup code it asks for is printed in the app's "
              "log (docker compose logs larder).")
        sys.exit(0)
    import logging
    import uvicorn

    class _QuietHealth(logging.Filter):
        """The Docker healthcheck polls every 30 s; keep it out of the log."""
        def filter(self, record):
            args = record.args       # (client, method, path, http version, status)
            return not (isinstance(args, tuple) and len(args) >= 3 and args[1] == "GET"
                        and str(args[2]).split("?")[0] == "/api/health/live")

    logging.getLogger("uvicorn.access").addFilter(_QuietHealth())
    # timeout_graceful_shutdown: the SSE /api/events streams never close on their
    # own, so without a cap uvicorn waits the full stop timeout for them to drain
    # and gets SIGKILLed - a ~10s outage on every deploy. Capping it force-closes
    # the streams after 2s (the browser auto-reconnects), so a restart is ~2s.
    uvicorn.run(app, host=HOST, port=PORT, log_level="info",
                timeout_graceful_shutdown=2, proxy_headers=True,
                forwarded_allow_ips=TRUSTED_PROXIES, server_header=False)
