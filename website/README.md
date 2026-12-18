# MP3ier — standalone website

This directory contains the independent browser website. It is intentionally separate from `webapp/`, which remains the existing Telegram Mini App.

## Current implementation

- Responsive desktop/mobile landing page with Russian and English UI.
- Music search via the existing `/api/search` endpoint.
- Telegram-based sign-in via `/api/auth/start` and `/api/auth/poll`.
- MP3 preparation/download via `/api/prepare`.
- Browser playback controls and MP3 downloads.
- Trending tracks from `/api/trending`.
- Personal library: favorites, listening history, and playlists.
- Playlist creation, track management, and custom cover uploads.
- Lyrics lookup through `/api/lyrics`.
- Personalized Yandex Music Wave through `/api/wave` (requires an available Yandex account in the bot).
- Listening-time and history reporting through `/api/listen`.
- No changes to the existing Mini App routes or assets.

## Deployment model

Deploy this directory as a separate virtual host/subdomain. Configure that host to serve these static files and reverse-proxy only `/api/*` to the existing MP3ier backend at `127.0.0.1:8091`. Do not replace or rewrite the existing `airis-cm.ru/music` location.

The Telegram login flow relies on the existing backend session cookie and bot login flow. Before enabling it on a new hostname, verify cookie domain/SameSite settings and add the hostname to the Telegram bot's allowed web app domains if required.

## Pending before production

- Confirm the final hostname for this separate site.
- Add final Privacy Policy and Terms text (the current links are placeholders until reviewed).
- Test Telegram auth, search, playback, download, trending, lyrics, Wave, favorites, playlist cover upload, and listening history through the reverse proxy.
- Add the configured Yandex Metrica counter ID and SEO sitemap/robots metadata.
- Verify that the reference site's detailed page structure and animations are represented; the original `app.humy.xyz` was not accessible to automated inspection during this initial scaffold.

## Development checks

Run the static checks before publishing changes:

```bash
node --check website/site.js
python website/checks.py
```

The `.github/workflows/website-checks.yml` workflow runs these checks for changes to the `website` branch and website pull requests. These checks cover JavaScript syntax, duplicate HTML IDs, referenced local assets, and JavaScript-to-HTML element bindings; they do not replace end-to-end browser testing.

## Deployment status

The standalone site is prepared in this branch only. It has not been deployed. The existing `https://airis-cm.ru/music` Mini App and its server configuration remain untouched.
