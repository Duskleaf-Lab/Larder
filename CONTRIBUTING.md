# Contributing

Thanks for wanting to help. Larder is intentionally small: one Python
backend file, one recommendation module, and a vanilla-JS frontend with no
build step. Please keep it that way.

## Running it locally

```bash
docker compose up -d --build          # the full stack
docker compose logs -f larder         # setup code and logs
```

Without Docker: `pip install fastapi "uvicorn[standard]"`, put yt-dlp,
ffmpeg and deno on your PATH, then
`YTDL_DOWNLOADS_DIR=./data YTDL_DB_PATH=./state/history.db python app.py`.
Edits under `static/` are picked up on reload.

## Before opening a pull request

- `python -m py_compile app.py reco.py`
- `for f in static/*.js; do node --check "$f"; done`
- Try the change in a browser, on a phone-sized window too.
- Keep comments about *why*, not about what changed.
- Any HTML built from data goes through `esc()` (or `safeUrl()` for links
  and images). Any URL the server fetches goes through `validate_url()`.

## A note on AI-written code

Most of this codebase was written with AI assistants. AI-assisted pull
requests are welcome too, as long as you have read, run and understood the
change you are submitting.
