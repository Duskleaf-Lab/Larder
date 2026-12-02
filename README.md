<p align="center">
  <img src="static/logo.svg" width="96" height="96" alt="Larder logo">
</p>

<h1 align="center">Larder</h1>

<p align="center">
  <b>Your self-hosted video pantry.</b><br>
  Stock it with videos, playlists, series and music. Watch it anywhere, even offline.
</p>

<p align="center">
  <img src="docs/screenshot-watch.png" alt="The Larder library" width="860">
</p>

Larder is a small web app you run on your own server. Paste a link and it
downloads the video (or the whole playlist, series or album) with
[yt-dlp](https://github.com/yt-dlp/yt-dlp), keeps it in a tidy library, and
plays it back in any browser. On a phone it installs as an app and can keep
your next few episodes on the device for the plane. If you run a local LLM, it
can also restock the shelves overnight with things you are likely to enjoy.

One Docker container, one SQLite file, no accounts, no cloud.

> [!NOTE]
> **This is vibe-coded, and it was built for personal use.** I made Larder for
> myself, almost entirely with AI coding assistants, and used it every day on
> my own server. Friends kept bugging me for it, so here it is. It works well
> for me and it has had a security review, but it has not had the scrutiny of
> a long-lived project, and I can't promise support. Read the
> [security notes](#security), keep it off the open internet unless it is
> behind a proper reverse proxy, and issues and pull requests are welcome.

## Features

- **Paste and go.** Videos, playlists, channel series, live streams (recorded
  from the start) and audio-only as MP3. Always H.264 + AAC in MP4, so every
  phone plays it smoothly with hardware decoding.
- **A real library.** Search, filter by channel, sort, rate. Multi-part shows
  are grouped automatically, gaps are spotted ("you have parts 1-9 and 11"),
  and the missing parts can be fetched in one tap.
- **Watch anywhere.** A proper player with resume, a queue and media-session
  controls. An Audio tab with artists, moods, playlists and shuffle.
- **Offline on your phone.** Install it as a PWA (needs HTTPS, see below), tap
  save, and it plays on the plane. Auto-keep holds your newest unwatched items
  within a size cap and drops them once watched. Progress syncs back later.
- **Captions done right.** Picks the track in the spoken language when it is
  one of yours, cleans YouTube's auto-captions, merges them into the file so
  VLC shows them too, and can burn them into a copy for players that cannot.
- **Storage that looks after itself.** A library cap and a free-space floor.
  When room is needed, the oldest and least used go first; anything you have
  watched or liked outlives what you never opened.
- **Optional AI, all local.** Point it at any OpenAI-compatible server
  (Ollama, LM Studio, llama.cpp, vLLM) and you get nightly picks shaped by
  what you actually finish, a "find me something" chat ("something calm, less
  reaction videos"), and a separate Learn tab for study picks. Nothing leaves
  your network. Off by default.
- **Small and boring to run.** FastAPI + SQLite + vanilla JS, no build step.
  yt-dlp updates itself so YouTube changes do not break it for long.

<p align="center">
  <img src="docs/screenshot-phone.png" alt="Larder on a phone" width="260">
  &nbsp;&nbsp;
  <img src="docs/screenshot-add.png" alt="Adding a video" width="560">
</p>

## Quick start

You need Docker with the Compose plugin (Docker Desktop, or Docker Engine on
Linux, amd64 or arm64 such as a Raspberry Pi 4/5).

```bash
git clone https://github.com/Duskleaf-Lab/Larder.git larder
cd larder
docker compose up -d --build
docker compose logs larder | grep "Setup code"
```

Open <http://localhost:8231>, enter the setup code from the log, and choose a
password. That's it. Paste a link on the **Add** tab.

The compose file also starts a small companion service,
[bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider),
which answers YouTube's "proof of origin" checks. Without it many downloads
are throttled or refused.

### Using it from your phone and other devices

The port is bound to `localhost` by default, so nothing on your network can
reach it until you decide how. Pick one:

- **On your home network or Tailscale.** In `.env` set `LARDER_BIND=0.0.0.0`,
  then `docker compose up -d`. Open `http://<server-ip>:8231`.
- **Behind a reverse proxy with HTTPS** (Caddy, nginx, Traefik,
  `tailscale serve`, Cloudflare Tunnel). Point the proxy at
  `127.0.0.1:8231`. Set `YTDL_TRUSTED_PROXIES` to the proxy's address so
  login rate limits see real client IPs, and `YTDL_ALLOWED_HOSTS` to your
  domain.

Saving videos to a phone for offline use relies on service workers, which
browsers only allow over **HTTPS** (or on `localhost`). Plain `http://` on a
LAN works for everything else. `tailscale serve` is the quickest way to get a
valid HTTPS address for a home server.

### Where things live

| Path in the container | Compose volume | What |
|---|---|---|
| `/data` | `larder-media` | Downloaded media |
| `/state` | `larder-state` | `history.db` (library, ratings, settings) and daily backups |

To use folders on the host instead, set `LARDER_MEDIA=/srv/larder/media` and
`LARDER_STATE=/srv/larder/state` in `.env`. The container runs as
`PUID:PGID` (default `1000:1000`) and takes ownership of those folders on
start; set `PUID`/`PGID` to your own user if you want to manage the files.

### Updating

```bash
git pull
docker compose up -d --build
```

yt-dlp updates itself when the container starts and once a day, so you only
need to rebuild for Larder's own changes. Set `YTDL_AUTO_UPDATE=false` to pin
it.

## Configuration

Most settings live on the **Settings** page (gear icon) and take effect at
once. Environment variables in `.env` set the starting values; anything you
save on the Settings page wins over them. Copy `.env.example` to `.env` to
start.

<details>
<summary><b>All environment variables</b></summary>

**Deployment (compose only)**

| Variable | Default | Meaning |
|---|---|---|
| `LARDER_BIND` | `127.0.0.1` | Host address the port is published on. `0.0.0.0` for LAN access |
| `YTDL_HOST_PORT` | `8231` | Host port |
| `LARDER_MEDIA` / `LARDER_STATE` | named volumes | Host folders for media / database instead of volumes |
| `PUID` / `PGID` | `1000` | User and group the app runs as |
| `LARDER_IMAGE` | `larder:local` | Image to run, e.g. `ghcr.io/duskleaf-lab/larder:latest` to skip building |

**Access and security**

| Variable | Default | Meaning |
|---|---|---|
| `YTDL_AUTH_READS` | `true` | Require sign-in to watch, not only to change things |
| `YTDL_TRUSTED_PROXIES` | `127.0.0.1` | Proxies whose `X-Forwarded-*` headers are believed (comma separated, `*` = any) |
| `YTDL_ALLOWED_HOSTS` | `*` | Host names the app answers to; set it to stop DNS rebinding |
| `YTDL_ALLOWED_CIDRS` | everything | Optional client IP allowlist. Not a security boundary behind Docker or a proxy |

**Library and downloads**

| Variable | Default | Meaning |
|---|---|---|
| `YTDL_LIBRARY_MAX_GB` | `40` | Library size cap |
| `YTDL_MIN_FREE_GB` | `10` | Free disk to always keep |
| `YTDL_LIBRARY_TTL_DAYS` | `30` | When room is needed, items older than this go first |
| `YTDL_MAX_CONCURRENT` | `2` | Parallel downloads |
| `YTDL_RATE_LIMIT_MB` | `0` | Download speed limit in MB/s, `0` = none |
| `YTDL_DEFAULT_MAX_HEIGHT` | `0` | Default resolution cap (`0` = best, else 1080/720/480/360) |
| `YTDL_DEFAULT_AUDIO_KBPS` | `192` | MP3 bitrate |
| `YTDL_LIVE_MAX_GB` | `25` | A live recording stops at this size |
| `YTDL_FORCE_IPV4` | `true` | Talk to YouTube over IPv4 (it bot-checks IPv6 far more). `false` on IPv6-only hosts |
| `YTDL_AUTO_UPDATE` | `true` | Update yt-dlp at start and daily |
| `YTDL_POT_PROVIDER` | set by compose | URL of the bgutil PO-token provider |

**Captions**

| Variable | Default | Meaning |
|---|---|---|
| `YTDL_SUBS` | `true` | Fetch captions for new downloads |
| `YTDL_SUB_LANGS` | `en` | Caption languages, `;` separated, e.g. `en;es`. First is the fallback; a video spoken in another of them gets that language |
| `YTDL_EMBED_SUBS` | `true` | Merge captions into the MP4 |
| `YTDL_PREBURN` | `false` | Render a copy with captions burned in after each download (CPU heavy) |
| `YTDL_BURN_CACHE_GB` | `30` | Space for burned-in copies; least recently used go first |

**AI (optional)**

| Variable | Default | Meaning |
|---|---|---|
| `YTDL_RECO_ENABLED` | `false` | Nightly picks |
| `YTDL_LEARN_ENABLED` | `false` | Learning picks on the Learn tab |
| `YTDL_LLM_URL` | `http://host.docker.internal:11434/v1` | OpenAI-compatible chat server |
| `YTDL_LLM_MODEL` | empty | Chat model name |
| `YTDL_EMBED_URL` | `http://host.docker.internal:11434/v1` | Embeddings server |
| `YTDL_EMBED_MODEL` | empty | Embedding model, e.g. `nomic-embed-text` |
| `YTDL_LLM_API_KEY` | empty | Bearer token for both servers, if they need one |
| `YTDL_RECO_TIME` / `YTDL_RECO_TZ` | `00:30` / `UTC` | When the nightly run happens |
| `YTDL_RECO_MAX_ITEMS` | `8` | Suggestions per run |
| `YTDL_RECO_AUTO_PICKS` | `2` | How many of them download by themselves |
| `YTDL_RECO_MAX_GB` | `15` | Disk budget per run |
| `YTDL_RECO_SPACING_MIN` | `20` | Gap between auto-downloads |
| `YTDL_RECO_MIN_SECONDS` | `180` | Shortest video ever auto-picked (no Shorts) |
| `YTDL_RECO_OLD_DAYS` | `60` | Older videos need a confident pick |
| `YTDL_LEARN_SHARE` | `3` | 1 in N auto-downloads is a learning pick |
| `YTDL_LEARN_TOPICS` / `_STYLE` / `_AVOID` | empty | `;` separated lists, also editable in Settings |

</details>

### Turning on the AI features

Run any OpenAI-compatible server. With [Ollama](https://ollama.com) on the
same machine:

```bash
ollama pull qwen3:8b
ollama pull nomic-embed-text
```

Ollama listens only on `localhost` by default, which a container cannot
reach; start it with `OLLAMA_HOST=0.0.0.0` (or point Larder at another
machine's address). Then on **Settings > AI connection** set the server URL to
`http://host.docker.internal:11434/v1`, pick the chat and embedding models,
press **Test**, and switch on **Nightly picks** (and **Learning picks** if you
want the Learn tab). A 7-14B model is plenty; the ranker sends titles and
channel names, never video files.

## Security

- **One password guards everything.** The first visitor cannot claim a fresh
  instance: setting the password needs the one-time code printed in the
  server log. Passwords are hashed with scrypt; sessions are random tokens
  stored hashed, in `HttpOnly`, `SameSite=Strict` cookies (`Secure` behind
  HTTPS). Writes from other sites are refused. Logins are rate limited.
- **Forgot the password?** `docker compose exec larder python app.py reset-admin`,
  then open the app and set a new one with the new setup code from the log.
- **Downloads are fenced.** Links must be `http(s)` to a public address, so
  the app cannot be pointed at your router or other services on your
  network.
- **The container runs as an unprivileged user** and only writes to `/data`,
  `/state` and its own copy of yt-dlp.
- **If you expose it to the internet**, put it behind a reverse proxy with
  HTTPS, set `YTDL_ALLOWED_HOSTS` and `YTDL_TRUSTED_PROXIES`, and use a long
  password. Found a vulnerability? See [SECURITY.md](SECURITY.md).

## Troubleshooting

- **"Sign in to confirm you're not a bot".** Check that the
  `bgutil-provider` container is running (Settings > Health shows "Anti-bot
  token service"). Keep `YTDL_FORCE_IPV4=true`. Data-centre IPs are
  bot-checked much harder than home connections.
- **Downloads suddenly fail for everything.** YouTube changed something.
  Restart the container to update yt-dlp right away:
  `docker compose restart larder`.
- **Permission denied on a bind mount.** Set `PUID`/`PGID` to the owner of the
  folder (`id -u`, `id -g`).
- **The "save to device" button is missing on my phone.** That needs HTTPS;
  see [Using it from your phone](#using-it-from-your-phone-and-other-devices).

## Please download responsibly

Larder is a personal tool for keeping videos you are allowed to keep. Respect
the creators you watch and the terms of the sites you use, and do not use it
to redistribute other people's work. You are responsible for what you
download.

## How it's built

- `app.py`: the whole backend (FastAPI). Downloads, library, player API,
  storage policy, auth, settings.
- `reco.py`: the recommendation engine. Standard library only; talks to your
  LLM over the OpenAI API.
- `static/`: the frontend. Vanilla JS and CSS, no build step, a service worker
  for offline.
- `Dockerfile`: `python:3.14-slim` with ffmpeg, a self-updating yt-dlp, deno
  (yt-dlp's JavaScript runtime for YouTube) and the bgutil PO-token plugin.

Run it without Docker for development:

```bash
pip install "fastapi" "uvicorn[standard]"
# yt-dlp, ffmpeg and deno on PATH
YTDL_DOWNLOADS_DIR=./data YTDL_DB_PATH=./state/history.db python app.py
```

## Contributing

Issues and pull requests are welcome. See [CONTRIBUTING.md](CONTRIBUTING.md).

## Credits

Standing on [yt-dlp](https://github.com/yt-dlp/yt-dlp),
[FFmpeg](https://ffmpeg.org), [Deno](https://deno.com),
[bgutil-ytdlp-pot-provider](https://github.com/Brainicism/bgutil-ytdlp-pot-provider),
[FastAPI](https://fastapi.tiangolo.com) and SQLite. See [NOTICE](NOTICE).

## License

[MIT](LICENSE)
