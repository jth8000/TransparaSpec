# Threat model (server)

Covers the Phoenix API as it is now: pre-beta, never deployed, with no money flowing yet. The client's side (credentials, session lifecycle, rendering, deep links, the web build) is in [client.md](client.md). Known gaps that already have a decision pending are in [`SECURITY.md`](../../SECURITY.md) and [`docs/open-questions.md`](../open-questions.md); this page doesn't repeat them beyond a pointer.

## What we protect

| Asset | Where it lives | Why it matters |
|---|---|---|
| Account access | Bearer tokens (`users_tokens`, context `api`, SHA-256 hashed, 60 days); sign-in codes (`login_codes`, HMAC with `LOGIN_CODE_SECRET`, 10 minutes, 5 guesses); magic-link tokens (SHA-256 hashed, 15 minutes) | Whoever holds a token is the user. |
| Viewing history | `engagement_events`, `impressions` (both partitioned by month), `view_engagements` | It reveals what someone watched, and when. |
| Interest profile | `user_topic_affinity`, `user_creator_affinity`, learned from views | An inferred profile; the user can inspect and erase it. |
| Algorithm settings | `user_algorithm_settings`, `algorithm_settings_snapshots` | They steer the user's feed, and every impression records them. |
| Creator content | `content_items` and payload tables; video bytes at the provider | Integrity and availability of uploads; removal must stick. |
| Consent record | `consents`, plus `consent_version` on every event and impression | Pillar 2: data use must match what was consented. |
| Money (future) | Ledger, not built yet (Phase 3) | Out of scope until it exists. |

Birthdates are checked at onboarding and never stored, only the attestation time (`age_attested_at`).

## Who might attack

- **Anonymous internet clients.** They can reach sign-in, public reads, the webhook endpoint and the WebSocket upgrade.
- **Signed-in users.** They can reach everything onboarded users can, and try to read or change other users' data, or skew shared rankings (trending, quality, co-engagement) with fabricated events.
- **Someone who controls a user's inbox, or a link scanner inside it.** They can use the magic link or the code.
- **The video provider, or someone forging its webhooks.**
- **A compromised dependency.** CI runs `make security`, and Dependabot proposes updates.
- **An operator with database access.** Tokens and codes are stored hashed, so a database dump doesn't hold usable credentials.

## Trust boundaries

```
Expo client ──HTTPS/WSS──▶ Phoenix API ──▶ Postgres
  (untrusted)                │  ▲
                             │  └── webhooks (HMAC) ── video provider
                             └──▶ Oban jobs ──▶ video provider API, ML service (bearer secret; see ml-service.md)
```

- **Everything the client sends is untrusted.** That includes engagement events (see [open-questions](../open-questions.md), "Engagement abuse"), positions on the feed channel, and session ids, which the client mints.
- **Video bytes never pass through Phoenix in production.** The client uploads straight to the provider. The provider calls back with a signed webhook.
- **The ML service is called only from Oban jobs** (`TSpec.ML`, from `TSpec.Analysis`), with a shared bearer secret (`TSPEC_ML_SECRET`, required in production when `TSPEC_ML_URL` is set: [prod_config_test](../../apps/server/test/tspec/prod_config_test.exs): "the ML service is off unless TSPEC_ML_URL is set, and then needs its secret"). It returns scores, never decisions (ADR 0003), and in shadow mode nothing it returns reaches `content_topics` ([analysis_test](../../apps/server/test/tspec/analysis_test.exs): "shadow mode: labels from the service are kept on the analysis, never written as topic labels"). Phoenix sends it only the provider's playback URL for a video, never a URL from a user; the service fetches it only from allowlisted hosts. Its own entry points, media fetching and limits are in [ml-service.md](ml-service.md).
- **What the service sends back is stored, not trusted to be small.** Its error codes are logged and stored only if they're short words ([ml.ex](../../apps/server/lib/tspec/ml.ex)), never its `detail`. Transcripts and embeddings are stored per item, and deleted with it (I41).

## Entry points

`/dev/*` routes (LiveDashboard, the mailbox) and the local video provider are compiled into dev and test only. [prod_config_test](../../apps/server/test/tspec/prod_config_test.exs): "production compiles out the dev routes (LiveDashboard, the mailbox)"; [prod_config_test](../../apps/server/test/tspec/prod_config_test.exs): "production never registers or serves the local video provider".

| Entry point | Auth | Limits | Notes |
|---|---|---|---|
| `POST /api/auth/request` | none | per client address: 10 per 10 minutes (per node); per email address: 5 an hour, 10 a day (counted from `login` tokens in Postgres, so exact across nodes; a successful sign-in deletes them, which resets the count) | Always 202 for a well-formed email, so it doesn't reveal whether an account exists. Creates the account on first use. |
| `POST /api/auth/verify` | none | per client address: 30 per 10 minutes (per node); per code: 5 guesses | `{email, code}` or `{email, token}`. The token must match the email (I3 in [concurrency.md](concurrency.md)). |
| `DELETE /api/auth/session` | bearer | — | Revokes the token and closes its sockets (I4). |
| Public `GET`s: `/api/health`, `/api/openapi`, `/consent/current`, `/topics`, `/users/:handle`, `/content/:id`, `/feed/latest` | none | — | `content/:id` shows ready public items, or the caller's own non-removed items. `/api/openapi` is the public API spec. |
| `GET /api/me`, `POST /api/onboarding` | bearer | — | Onboarding rejects under-13s and deletes the account. |
| Everything else under `/api` (content, follows, feeds, events, algorithm settings, interests, impressions) | bearer and onboarded | none yet on `POST /api/events` or `PUT /api/algorithm/settings` | Owner checks are in the contexts (`get_own_item/2`, user-scoped queries). Events: at most 100 per batch, timestamps within 7 days, session ids at most 64 bytes, only content the caller can see. Settings: each change re-ranks, and may refill, every live session of the user (at most 10). However many topics are boosted, the `topic` source's budget for them totals at most 300 items per gather, or one per topic past 300 topics (360 at most, the whole taxonomy) (`Candidates.explicit_per_topic/1`; [ranking_test](../../apps/server/test/tspec/feed/ranking_test.exs): "boosting many topics can't grow the topic source past its cap"), so one request can't inflate the candidate pool. |
| WebSocket `/socket?token=` | bearer (at connect); `Origin`, if sent, must be `https://PHX_HOST` or `CLIENT_URL`'s origin | — | The token is filtered from logs. `user:<id>` is joinable only for your own id. `feed_session:<uuid>` is namespaced by user id in both the `:global` name and the PubSub topic, so a guessed session id reaches only your own session. LiveView's `/live` socket is mounted only with the dev routes. |
| `POST /api/webhooks/video/:provider` | HMAC over the raw body | body at most 1 MB (413 above) | Cloudflare: `time` must be within 5 minutes; a replay inside that window is applied idempotently. |
| `/` and the server-rendered pages | none | — | Nonce-based CSP (`TSpecWeb.ContentSecurityPolicy`). Only the home page exists in production. |

## Controls already in place

- **WebSocket origins:** production allows only the API's own origin and `CLIENT_URL`'s ([prod_config_test](../../apps/server/test/tspec/prod_config_test.exs): "the socket accepts the web client's and the API's origins, and no others"; M27), and doesn't mount `/live` ([prod_config_test](../../apps/server/test/tspec/prod_config_test.exs): "without the dev routes, the endpoint doesn't mount LiveView's /live socket"; M28).
- **Credentials at rest:** API tokens, magic-link tokens and sign-in codes are stored only as hashes or HMACs ([api_login_test](../../apps/server/test/tspec/accounts/api_login_test.exs): "stores only an HMAC of the code"; [api_login_test](../../apps/server/test/tspec/accounts/api_login_test.exs): "are stored hashed").
- **Sign-in:** per-address and per-email limits (I1, I2); a magic link that doesn't sign in until the user taps it, and only for the address it names (I3).
- **Rate limits per client address,** keyed on `Fly-Client-IP` in production ([rate_limit_test](../../apps/server/test/tspec_web/rate_limit_test.exs): "comes from the configured proxy header, so limits are per real client").
- **Logs:** `token`, `code`, `secret` and `password` parameters are filtered.
- **Request bodies:** at most 1 MB, refused before routing or auth ([text_limits_test](../../apps/server/test/tspec_web/controllers/text_limits_test.exs): "a JSON body over 1 MB is refused before it's parsed or authenticated"), webhooks included ([video_webhook_controller_test](../../apps/server/test/tspec_web/controllers/video_webhook_controller_test.exs): "a body over the parser's limit is refused, not buffered"); no multipart parsing in production.
- **User text:** captions, post bodies, display names and bios are limited in characters (graphemes, as the client counts) and in bytes, 16 per character (`TSpec.TextLimit`). A character can carry any number of combining marks, so a character limit alone let a 300-character bio run to megabytes, stored and sent to everyone who views the profile ([text_limits_test](../../apps/server/test/tspec_web/controllers/text_limits_test.exs): "text that's short in characters but long in bytes is refused"; M43). Natural text doesn't come near the byte cap ([text_limits_test](../../apps/server/test/tspec_web/controllers/text_limits_test.exs): "natural text at the character limit fits the byte caps"). Handles and emails are matched with `\A…\z`: `$` also matches before a final newline, so `"alice\n"` was a second, distinct "alice" ([text_limits_test](../../apps/server/test/tspec_web/controllers/text_limits_test.exs): "a handle or email with a trailing newline is refused"; M42). Emails are at most 254 bytes, SMTP's limit.
- **Transport:** TLS to Postgres with certificate verification by default ([prod_config_test](../../apps/server/test/tspec/prod_config_test.exs): "the database connection uses verified TLS unless DATABASE_SSL=false").
- **Static analysis and advisories:** `make security` runs `mix hex.audit`, Sobelow and the npm audit check in CI, on every push and weekly. Sobelow false positives are marked in the code with the reason.

## Known gaps

Tracked elsewhere, listed here so a reviewer sees the whole picture:

- **Engagement events are client-reported.** There's no view attestation and no rate limit on `POST /api/events`. Shared rankings count distinct users, but sybil accounts are cheap. ([open-questions](../open-questions.md))
- **The web client keeps its bearer token in `localStorage`.** ([open-questions](../open-questions.md), "Web sessions")
- **No moderation, reporting, CSAM matching, account export or account deletion yet.** (Phase 2, [roadmap](../roadmap.md))
- **Per-address rate limits are per node.** With N nodes, each address effectively gets N times the limit. The private beta runs one node ([ADR 0013](../adr/0013-single-machine-private-beta.md)). The per-email caps are exact either way.
- **No admin interface or role.** LiveDashboard is dev-only.
- **No alerting on analysis failures.** A video's permanent extraction error is stored with it (`content_extractions.error`), so a spike (a provider format change, an ffmpeg build that crashes) shows in one query, and `mix tspec.ml.backfill --retry-errors` re-runs them once fixed. An outage (of the service or the media host) or a wrong secret isn't stored: jobs wait for up to a day, then give up as `cancelled` with a `gave_up_waiting` error in `oban_jobs`, and the nightly backfill queues their items again (I44). So a wrong secret or allowlist shows only as jobs that keep waiting, and so would a video the media host never serves (a 5xx for that asset alone): it's tried about a hundred times a day, each a quick failed fetch, until someone looks. Nothing pages anyone yet (Phase 2 operations).
- **Playback URLs are unsigned.** Both providers' HLS manifests are public by URL, which is also how the ML service fetches them. If Phase 2 signs playback, the service needs a signed URL too.
