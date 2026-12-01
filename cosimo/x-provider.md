# X provider

The hub posts to X through `providers/x.py`, added 1 December 2026 for the
founders' show clips (EXE-269). Upstream BrightBean has no X provider; its only
X request is the open [X/Twitter issue #19](https://github.com/brightbeanxyz/brightbean-studio/issues/19).

## Source

The provider is copied from a BrightBean-derived repository that wrote it
against the same `SocialProvider` base classes:
[hemantsatishjadhav06-ai/calander-9-](https://github.com/hemantsatishjadhav06-ai/calander-9-),
commit `2550c8c9f393f2bf3ba38e2b7c0c16e7bc3cbad6`, AGPL-3.0, the same licence
as this fork.

Copied without change:

- `providers/x.py`: OAuth 2.0 with PKCE, profile reads, and posts with text, up
  to four images, or one video, through X API v2 media upload.
- `tests/providers/test_x.py`.

Copied and fitted to this fork:

- The `x` platform choice, its credential fields, and `PLATFORM_X_CLIENT_ID`
  and `PLATFORM_X_CLIENT_SECRET` settings.
- X's 280-character weighted count in `caption_wire_length`.
- HTTP 402 handling: when the X developer account runs out of credits, the
  health check keeps the account connected and says to add credits.
- No analytics, comments, or messages for X, because X bills every read.
- The connect page card and icon.
- Migrations `credentials/0006`, `social_accounts/0026`, and `social_accounts/0027`.

Not copied: that repository's brand workspaces and approval gate, which this
hub doesn't use.

## What must happen before X posts

1. Deploy this commit to the hosted hub. The migrations add the `x` choice and
   its admin rows; they change no existing data.
2. Eliot creates an X developer app at `console.x.com` with OAuth 2.0 (web app,
   confidential client) and the callback
   `https://publisher-web-production-e78fb5fd.up.railway.app/social-accounts/callback/x/`,
   then buys API credits. The X API is pay-per-use: a post costs $0.015, or
   $0.20 with a link ([X API pricing](https://docs.x.com/x-api/getting-started/pricing)).
3. Set `PLATFORM_X_CLIENT_ID` and `PLATFORM_X_CLIENT_SECRET` on the web and
   worker services.
4. Connect the Cosimo X account in the hub, and add it to the Review board API
   key's allowlist.

Until then, the content engine posts X versions through x.com in Chrome
(`content-engine/runbooks/publish.md`, "Post the X version").

## Tests

`pytest apps tests` against PostgreSQL: 2,906 passed. Two tests fail with and
without this change, because they depend on today's date:
`test_history_keeps_180_days_and_drops_arbitrary_old_response_payloads` and
`test_the_sweep_asks_for_the_window_since_the_last_sweep`.
