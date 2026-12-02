# Security policy

Larder is a self-hosted app that people run on their own servers, so
security bugs matter even though it is a small project.

## Reporting a vulnerability

Please **do not open a public issue**. Use GitHub's private
[security advisory](../../security/advisories/new) form on this repository
instead. Include what you found, how to reproduce it, and the impact you
expect. You should get an answer within a week.

## Scope

In scope: anything that lets someone who is not the admin read the library,
change anything, run commands, reach other hosts through the server (SSRF),
or run script in the admin's browser (XSS).

Out of scope: attacks that need the admin password or shell access to the
host, and denial of service by a signed-in admin.

## Known limits

- Links are checked to point at a public address before yt-dlp fetches
  them, but yt-dlp then follows redirects on its own. A signed-in admin who
  adds a link that redirects into the private network could make the server
  request it. Only the admin can add links; if that matters in your setup,
  run the container on a network that cannot reach your LAN.

## Hardening checklist for operators

- Keep the published port on `127.0.0.1` (the default) unless you need LAN
  access; put a reverse proxy with HTTPS in front for anything wider.
- Set `YTDL_ALLOWED_HOSTS` and `YTDL_TRUSTED_PROXIES` when behind a proxy.
- Use a long, unique password. Keep `YTDL_AUTH_READS=true`.
- Rebuild now and then (`git pull && docker compose up -d --build`).
