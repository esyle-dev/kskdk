# MP3ier — standalone website

This directory contains the independent browser website. It is intentionally separate from `webapp/`, which remains the existing Telegram Mini App.

## Current implementation

- Responsive desktop/mobile landing page with Russian and English UI.
- Music search via the existing `/api/search` endpoint.
- Telegram-based sign-in via `/api/auth/start` and `/api/auth/poll`.
- MP3 preparation/download via `/api/prepare`.
- Browser playback controls.
- No changes to the existing Mini App routes or assets.

## Deployment model

Deploy this directory as a separate virtual host/subdomain. Configure that host to serve these static files and reverse-proxy only `/api/*` to the existing MP3ier backend at `127.0.0.1:8091`. Do not replace or rewrite the existing `airis-cm.ru/music` location.

The Telegram login flow relies on the existing backend session cookie and bot login flow. Before enabling it on a new hostname, verify cookie domain/SameSite settings and add the hostname to the Telegram bot's allowed web app domains if required.

## Pending before production

- Confirm the final hostname for this separate site.
- Add final Privacy Policy and Terms text (the current links are placeholders until reviewed).
- Test Telegram auth, search, playback, and download through the reverse proxy.
- Add the configured Yandex Metrica counter ID and SEO sitemap/robots metadata.
- Verify that the reference site's detailed page structure and animations are represented; the original `app.humy.xyz` was not accessible to automated inspection during this initial scaffold.
