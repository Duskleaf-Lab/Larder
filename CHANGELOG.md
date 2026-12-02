# Changelog

## 1.0.0

First public release.

- New name and look: Larder.
- First-run setup code (printed in the log) so nobody else can claim a fresh
  instance; sign-in required to watch as well as to change things.
- Runs as an unprivileged user (`PUID`/`PGID`); amd64 and arm64 images.
- PO-token provider ships as a compose sidecar; yt-dlp updates itself at
  start and daily.
- Caption languages are configurable (`YTDL_SUB_LANGS`).
- Burned-in-caption copies can be rendered ahead of time, with their own
  disk budget; render progress is reported correctly.
- Welcome screen for an empty library; AI-only screens explain how to turn
  AI on instead of showing empty controls.
- Security fixes: escaped error text in the queue, thumbnail fetches limited
  to public image URLs, stored API key only sent to the saved AI servers,
  safer ffmpeg subtitle paths, trusted-proxy and allowed-host settings.
