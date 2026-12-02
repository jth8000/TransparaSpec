# Server concurrency

Processes, locks and the invariants they protect, each with the test that proves it. For the design rationale, see [ADR 0011](../adr/0011-feed-sessions-and-live-rerank.md) (feed sessions) and [ADR 0012](../adr/0012-interest-model-and-controls.md) (interest model). What we're unsure of is in [unsure.md](unsure.md).

## Processes

`TSpec.Application` starts one `one_for_one` tree ([application.ex](../../apps/server/lib/tspec/application.ex)):

| Child | What it is | Scope |
|---|---|---|
| `TSpec.Repo` | Ecto pool (`POOL_SIZE`, default 10) | node |
| `DNSCluster` | connects nodes when `DNS_CLUSTER_QUERY` is set; idle otherwise | node |
| `Phoenix.PubSub` (`TSpec.PubSub`) | pg-based PubSub | cluster |
| `Oban` | queues `default: 10, media: 4, ml: 1, affinity: 5, ranking: 2, maintenance: 1`; `ml` runs one analysis at a time per node, since the ML service refuses a second request with 503 (I40–I44); cron jobs run on the leader only; `Oban.Lifeline` returns jobs orphaned by a stopped node to `available` after 30 minutes (I35) | cluster (via Postgres) |
| `TSpec.RateLimit` | Hammer, ETS | **node** |
| `:pg` scope `TSpec.Feed.Session` | groups `{:user, user_id}`: each user's live sessions | cluster |
| `TSpec.Feed.SessionSupervisor` | `DynamicSupervisor` for `Feed.Session` (`restart: :temporary`) | node |
| `TSpec.TaskSupervisor` | refill tasks (`async_nolink` from a session) | node |
| `TSpecWeb.Endpoint` | one transport process per socket, one process per joined channel | node |

### `Feed.Session` ([session.ex](../../apps/server/lib/tspec/feed/session.ex))

One GenServer per `{user_id, session_id}`, registered with `:global`. It caches about 500 scored candidates, the list it has served, the client's position and a revision `rev`. It's a cache: Postgres holds settings, impressions and exposures, and a new process rebuilds from them (`rebuild/1`).

- **Started by** `Session.ensure/3`. `GET /api/feed/for-you` calls it, and so does `FeedChannel` on the join and on every `at` and `update_settings` message, so any channel message can restart an idle session. If the user is at the cap, it first stops existing sessions (`make_room/1`, `GenServer.stop/3` with a 5 s timeout).
- **Stops itself** after 10 minutes idle. A crash isn't restarted; the next request starts a fresh process, which rebuilds.
- **Writes to Postgres from inside the process.** `Ranking.serve` inserts impressions for every page and re-rank.
- **Runs candidate SQL in two places:**
  - in `handle_continue(:load)`, synchronously: the first `next_page` call waits for it, with a 15 s call timeout;
  - in refill tasks, asynchronously: the task replies `{:refill, settings_version, candidates}`, and its `:DOWN` is handled if it crashes.
- **Re-reads labels and status** of its unserved items before each page and re-rank (`refresh_labels/1`, I34), because its cached candidates otherwise keep the labels they were gathered with.
- **Receives** `{:settings_changed, settings}` on `feed_settings:<user_id>`, and **broadcasts** `{:feed_reranked, ...}` on `feed_session:<user_id>:<session_id>`. The `FeedChannel` relays the latter.

### Settings change, end to end

1. `Transparency.update_settings/2` runs one transaction under `FOR NO KEY UPDATE` on the user row. It writes the settings, bumps `users.settings_version`, and, when turning non-personalized mode on, ratchets open views to `learnable = false`.
2. After commit, it broadcasts `{:settings_changed, settings}` to `feed_settings:<user_id>`.
3. Each of the user's sessions, on any node, re-ranks the items after the client's position, writes impressions for the new page and broadcasts `feed_reranked`. If boosted topics are missing from the cache, it starts a refill.
4. A broadcast that isn't newer than the session's `settings_version` is ignored. A refill result is merged only if the session is still on the version the refill ran under.

### Learning from a view

1. `POST /api/events` → `Events.record/2`, in one transaction:
   - takes `FOR SHARE` on the user row, to read the personalization mode;
   - inserts the events;
   - `Interests.track_views/4` creates or merges `view_engagements` rows under `FOR UPDATE` and recomputes `target_delta`;
   - if any view is dirty, queues an `AffinityWorker` job.
2. The `AffinityWorker` job runs `Interests.apply_dirty_views/2`, in one transaction:
   - takes a per-user advisory lock (`pg_advisory_xact_lock`);
   - claims dirty views `FOR UPDATE SKIP LOCKED`;
   - upserts `target_delta - applied_delta` into the affinities (in sorted key order, with a decay-aware upsert);
   - sets `applied_delta = target_delta`.
3. `AffinitySweepWorker` (every 10 minutes) re-queues users who still have dirty views, in case a job was discarded.

## Locks

| Lock | Taken in | Serializes | Waits? |
|---|---|---|---|
| `users` row `FOR NO KEY UPDATE` | `Accounts.within_login_email_limits/2` | counting and issuing sign-in emails for one address | yes |
| conditional `UPDATE login_codes … WHERE attempts < max` | `Accounts.claim_login_attempt/2` | spending one code guess | row lock for the statement |
| `users` row `FOR NO KEY UPDATE` | `Transparency.update_settings/2`, `reset_settings/1` | `settings_version` increments; mode switch vs. recording | yes |
| `users` row `FOR SHARE` | `Events.record/2` | reading the personalization mode for new views | yes, behind a pending `FOR NO KEY UPDATE` |
| `users` row `FOR KEY SHARE` (implicit) | any insert of a row with a foreign key to `users`: affinities, views, events, impressions, tokens | the user still existing | only behind a `FOR UPDATE`-strength lock. Besides `FOR UPDATE`, Postgres takes one for a `DELETE` of the row, and for an `UPDATE` that changes a uniquely indexed column (`users.email`, `users.handle`). That means onboarding (sets `handle`), the under-13 deletion, and account deletion in Phase 2. None of those waits on anything a foreign-key insert holds, so they can't form a cycle. |
| `view_engagements` rows `FOR UPDATE` | `Interests.track_views/4` | merging concurrent batches into one view | yes |
| advisory `affinity:<user_id>` (transaction-scoped) | `Interests.apply_dirty_views/2`, `Interests.forget/4` | all writes to one user's affinities | yes |
| `view_engagements` rows `FOR UPDATE SKIP LOCKED` | `Interests.apply_dirty_views/2` | claiming dirty views; skips rows a recording transaction holds | never |
| conditional `UPDATE content_items … WHERE status = 'processing'` | `Content.expire_stale_uploads/1`, `Content.finish/3` | leaving `processing` (expiry vs. provider event) | row lock for the statement |
| `content_items` row `FOR NO KEY UPDATE` | `Analysis.store_extraction/3`, `store_extraction_error/3`, `store_analysis/4` | storing an analysis vs. the item's removal (whose `UPDATE` takes the same lock) and caption edits | yes. An analysis writes only rows keyed by the item, and takes no other lock. |
| `:global` name lock | `Feed.Session.start_link/1` | one session process per `{user_id, session_id}` among connected nodes | yes, cluster-wide |

**User-row locks are `FOR NO KEY UPDATE`, never `FOR UPDATE`.** Every insert of a row that references `users` (a new affinity, view, event, impression or token) checks the foreign key, which takes `FOR KEY SHARE` on that user's row. `FOR UPDATE` blocks that check; `FOR NO KEY UPDATE` doesn't, and it still conflicts with `FOR SHARE` and with itself.

With `FOR UPDATE`, this interleaving deadlocked (I20):
1. The affinity worker claims a dirty view.
2. The switch to non-personalized locks the user row, and its ratchet waits for that view.
3. The worker inserts the user's first affinity for a topic, and the foreign-key check waits for the switch.

**Acquisition order.** A transaction that takes several of these takes them in this order:
- `users` row, then `view_engagements` rows. Both `Events.record/2` and the non-personalized ratchet do this.
- Advisory lock, then `view_engagements` rows (with `SKIP LOCKED`, so it never waits), then affinity rows (in sorted key order). New affinity rows also take `FOR KEY SHARE` on the `users` row, which only `FOR UPDATE` would block.

Only that one pair (I20) is tested. The ordering is otherwise argued, not tested for deadlocks under load (see [unsure.md](unsure.md), U7).

## Invariants

Each row names the guard, the test that proves it, and the mutation (in [`scripts/mutation_checks.py`](../../scripts/mutation_checks.py)) that breaks the guard and makes that test fail. `make mutation-check` re-runs all of them. A row without a mutation is enforced by the code's structure rather than one breakable line.

| # | Invariant | Enforced by | Test | Mutation |
|---|---|---|---|---|
| I1 | A sign-in code allows at most 5 guesses, even under a parallel burst. | The attempt is claimed by a conditional `UPDATE` before the comparison. | [login_code_concurrency_test](../../apps/server/test/tspec/accounts/login_code_concurrency_test.exs): "a burst of parallel wrong guesses can't spend more than the limit" | M1 |
| I2 | At most 5 sign-in emails an hour and 10 a day per address, even under a parallel burst. | The count and the insert run under `FOR NO KEY UPDATE` on the user row. | [login_code_concurrency_test](../../apps/server/test/tspec/accounts/login_code_concurrency_test.exs): "a burst of parallel sign-in requests can't send more emails than the cap" | M2 |
| I3 | A magic-link token signs in only with the address it was sent to. | `verify_login_token/2` matches `user.email` in the token query. | [api_login_test](../../apps/server/test/tspec/accounts/api_login_test.exs): "refuses a token presented with another address, and leaves it usable" | M3 |
| I4 | Signing out closes that token's sockets, and only those. | The socket id is a hash of the token; sign-out broadcasts `"disconnect"` to it. | [user_channel_test](../../apps/server/test/tspec_web/channels/user_channel_test.exs): "signing out closes that token's sockets, not the user's other devices" | M4 |
| I5 | One `Feed.Session` per `{user_id, session_id}` across connected nodes. | `:global` registration. | [session_cluster_test](../../apps/server/test/tspec/feed/session_cluster_test.exs): "another node reaches the same session instead of starting its own" | M5 |
| I6 | At most 10 live sessions per user (soft: concurrent starts can overshoot until the next start). | `:pg` group per user; `make_room/1`. | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "are capped: starting one more stops an existing one" | M6 |
| I7 | A session only applies settings newer than the ones it has. | The `settings_version` guard on `{:settings_changed, _}` (`v > state.settings.version`). | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a settings broadcast older than the session's version is ignored" | M7 |
| I8 | A refill that ran under older settings is discarded. | `apply_refill/4` matches on the current version. | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a refill that finishes after newer settings is discarded; the newer one wins" | M8 |
| I9 | A refill task that dies doesn't stall future refills. | The `:DOWN` handler for `refill_ref`. | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a refill task that crashes doesn't stall future refills" | M9 |
| I10 | Each view contributes exactly one delta, however many batches, retries or late commits. | `target_delta - applied_delta` is applied, then `applied_delta` catches up. | [interests_test](../../apps/server/test/tspec/feed/interests_test.exs): "one view contributes one delta, however many batches it spans"; [interests_test](../../apps/server/test/tspec/feed/interests_test.exs): "replaying a batch or re-running the worker changes nothing"; [interests_concurrency_test](../../apps/server/test/tspec/feed/interests_concurrency_test.exs): "a view committed late, after newer views were applied, is still applied" | M10 |
| I11 | "Forget" can't be undone by a worker already in flight. | The per-user advisory lock, plus `reset_at`. | [interests_concurrency_test](../../apps/server/test/tspec/feed/interests_concurrency_test.exs): "forgetting an interest can't be overwritten by a worker already in flight" | M11 |
| I12 | Nothing watched in non-personalized mode is learned, including a recording that races the switch. | `FOR SHARE` (record) against `FOR NO KEY UPDATE` (switch) on the user row; the ratchet only clears `learnable`. | [interests_concurrency_test](../../apps/server/test/tspec/feed/interests_concurrency_test.exs): "a record that starts during an uncommitted mode switch waits for it and sees the new mode"; [interests_concurrency_test](../../apps/server/test/tspec/feed/interests_concurrency_test.exs): "switching to non-personalized waits for an in-flight record, then ratchets its view" | M12, M13 |
| I13 | Every committed batch of view state gets an affinity job. | The job is inserted in the recording transaction and deliberately not unique. | [interests_concurrency_test](../../apps/server/test/tspec/feed/interests_concurrency_test.exs): "a view committed after the user's queued job already ran still gets its own job" | M14 |
| I14 | An event can mark only the caller's own impression as exposed. | `Events.verify_impressions/2`. | [ranking_test](../../apps/server/test/tspec/feed/ranking_test.exs): "a view_start can mark its impression exposed; someone else's impression id is dropped" | M15 |
| I15 | `final_score == Σ contributions`, bit for bit, through the stored JSON trace. | `Ranker.sum/1` defines the score; contributions are normalized for `jsonb`. | [ranker_test](../../apps/server/test/tspec/feed/ranker_test.exs): "final_score is exactly the sum of the trace, and each contribution is weight × value"; [ranker_test](../../apps/server/test/tspec/feed/ranker_test.exs): "the trace survives a JSON round-trip bit for bit" | M16 |
| I16 | A provider event can't revive an upload that expiry already failed. | Both status changes are conditional `UPDATE`s on `status = 'processing'`. | [content_test](../../apps/server/test/tspec/content_test.exs): "an event read before expiry commits can't revive the item" | M17 |
| I17 | Events and impressions carry the consent version from the server-side scope, never from the client. | `Events.record/2` and `record_impressions/2` take it from `%Scope{}`. | [events_test](../../apps/server/test/tspec/events_test.exs): "stamps the server-side consent version, ignoring anything the client sends" | — |
| I18 | "Why am I seeing this?" returns the trace and settings stored at serve time, never a recomputation. | `GET /api/impressions/:id` reads the `impressions` row and its settings snapshot. | [transparency_controller_test](../../apps/server/test/tspec_web/controllers/transparency_controller_test.exs): "returns the stored trace, and the settings as they were when served" | — |
| I19 | A user's impressions are private to them. | Every lookup filters on `user_id` and computes `served_at` from the id. | [transparency_controller_test](../../apps/server/test/tspec_web/controllers/transparency_controller_test.exs): "is private, and unknown ids are 404" | — |
| I20 | The affinity worker and a switch to non-personalized can't deadlock. | The switch locks the user row `FOR NO KEY UPDATE`, which doesn't block the worker's foreign-key check on a new affinity row. | [interests_concurrency_test](../../apps/server/test/tspec/feed/interests_concurrency_test.exs): "the affinity worker and a switch to non-personalized can't deadlock" | M18 |
| I29 | A hard-off topic stays filtered however many other labels an item has. | `Ranker.eligible?/3` and the SQL filter compare raw label confidence with the threshold, never the label's ranking share (ADR 0014). | [ranker_test](../../apps/server/test/tspec/feed/ranker_test.exs): "hard-off reads raw confidence: other labels can't dilute an off topic past the filter" | M29 |
| I30 | Explore slots keep their spacing through pages and live re-ranks. | `Session.next_items/2` passes the length of what it has served as `:start_position`, so `Ranker.rank/5` counts slots from the feed's real position (ADR 0015). | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a re-rank that lands just before a slot keeps the spacing" | M30 |
| I31 | An explore slot never presents a topic as new once this feed has shown it, including after the session rebuilds. | `Session` adds the topics of each item the client reports (`at`) to `seen_topic_ids`, rebuilt from stored exposures, and `ranking_features/1` counts them as known for every ranking and gather, refills included (ADR 0015, v1.3). | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a topic this feed has shown isn't offered as new again, even after a restart"; [session_test](../../apps/server/test/tspec/feed/session_test.exs): "refills and a restarted session's first gather use the shown topics too" | M31 |
| I32 | A live session ranks with the learned profile as of the latest applied views, and a forget re-ranks its tail. | `AffinityWorker` broadcasts `{:interests_changed, :learned}` after `apply_dirty_views/2` commits, and `Transparency.forget_*` broadcasts `:forgot` after the forget commits, on the per-user topic sessions already subscribe to. `Session` marks its features stale on `:learned` and re-reads them before the next page (or a refill that re-ranks); on `:forgot` it re-reads at once and re-ranks the tail (ADR 0011). | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a topic discovered mid-session gets its learned boost once the worker applies the view"; [session_test](../../apps/server/test/tspec/feed/session_test.exs): "forgetting an interest re-ranks the live feed without it" | M32, M33, M34 |
| I33 | A newly liked topic counts as covered only once a refill that targeted it has landed under the current settings. | The refill's reply carries the topics it targeted; `apply_refill/4` adds them to `gathered_topic_ids` only when its settings version matches. A refill that crashed or went stale leaves them to be targeted again (ADR 0011). | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a targeted refill that never lands leaves its topic to be targeted again" | M35 |
| I34 | A session ranks and serves its unserved cached items with the labels and status committed before the page request or re-rank. | A trigger on `content_topics` bumps `content_items.labels_version` on every label write. Before each page and re-rank, `Session.refresh_labels/1` reads the versions of its unserved items in one query, drops those no longer ready, and re-reads the labels of those whose version moved. `Candidates.hydrate/3` reads the version before the labels, so a write between the two reads is reloaded later rather than cached as current. Items already sent to the client aren't recalled (ADR 0011). | [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a label added after gathering is seen by hard-off on the next page"; [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a label written while the session gathers is still seen by hard-off"; [session_test](../../apps/server/test/tspec/feed/session_test.exs): "a removed item is dropped before an impression is written" | M36, M37 |
| I35 | A job left `executing` by a node that stopped mid-run (a deploy, a crash) runs again, and a job still running is never rescued as an orphan. | `Oban.Lifeline` moves jobs executing for over 30 minutes back to `available` (or `discarded` once out of attempts). It goes by time alone, so every worker's `timeout/1` must be shorter. Without it, an orphaned job stayed `executing` forever. | [oban_config_test](../../apps/server/test/tspec/oban_config_test.exs): "orphaned jobs are rescued, after longer than any job may run" | M38 |
| I40 | A score is stored only if the item's inputs haven't changed since the job read them, and an item whose inputs changed is scored again. | A caption edit bumps `content_items.analysis_generation` in its transaction. `Analysis.score_inputs/1` reads it with the inputs; `store_analysis/4` compares it under the item's lock and, if it moved, stores nothing and queues a fresh score. The edit queues one too, but it may have been absorbed by the very job that's now stale, if that job started between the edit's uniqueness check and its commit (ADR 0016). | [analysis_test](../../apps/server/test/tspec/analysis_test.exs): "a score made before a caption edit isn't stored; the item is scored again (I40)" | M45, M50 |
| I41 | Nothing is stored for a removed item: no transcript, frames, scores or embeddings. | Every analysis write locks the item `FOR NO KEY UPDATE` and checks it's still ready. `Content.remove_item/2`'s `UPDATE` waits for that lock, then `Analysis.delete_for/1` deletes everything in the same transaction. Without the lock, a removal could commit between a job's check and its write. | [analysis_test](../../apps/server/test/tspec/analysis_test.exs): "nothing is stored for a removed item, and removal deletes what was (I41)"; [analysis_concurrency_test](../../apps/server/test/tspec/analysis_concurrency_test.exs): "a removal waits for a score being stored, then deletes it (I41)" | M46, M47 |
| I42 | A newer analysis request is never absorbed by a job that has already started. | The workers' uniqueness covers only `available`, `scheduled`, `retryable` and `suspended` jobs, never `executing` ones. A running job may have read the old inputs, and a stale job's own fresh score (I40) would otherwise fold into itself. | [analysis_test](../../apps/server/test/tspec/analysis_test.exs): "only a job that hasn't started absorbs a duplicate (I42)" | M48 |
| I43 | The ML service gives up before Phoenix does, and an ML job is never rescued while it's still waiting. | Phoenix sends each request a deadline and waits 30 s longer: the service can overrun by one uninterruptible Whisper window. Each worker's `timeout/1` is longer than that wait, and Lifeline's 30 minutes is longer still (I35). | [ml_test](../../apps/server/test/tspec/ml_test.exs): "the wait outlasts the deadline by one uninterruptible Whisper window (I43)"; [analysis_test](../../apps/server/test/tspec/analysis_test.exs): "each job may run longer than it waits for the service (I43)" | M49 |
| I44 | Waiting for the ML service never uses up a job's attempts or records an error against the item, and a job doesn't wait forever. | `TSpec.ML` sorts answers by the service's own error code (`services/ml/contract/errors.json`). Only its verdict on the media is stored, and only its failures on the input (`deadline_exceeded`, `media_tool_killed`, `media_not_found`, `internal`) are attempts, 5, 10, 15... minutes apart. Busy, the network, a proxy, a media host that's down (`media_fetch_failed`), a wrong secret or allowlist, and a request it rejects as malformed (a version skew) snooze instead, which Oban doesn't count, for as long as the job has already waited (5 s to 15 minutes). `Analysis.Waiting` keeps when the job started waiting in its `meta`, with the attempt it belongs to, so the clock starts over after each answer about the item; after a day without one the job gives up without recording anything, and the nightly `Analysis.BackfillWorker` queues the item again. | [analysis_test](../../apps/server/test/tspec/analysis_test.exs): "an outage that outlasts every attempt records nothing, and the job carries on after it"; [analysis_test](../../apps/server/test/tspec/analysis_test.exs): "a job gives up after a day of waiting, still recording nothing, for the backfill to find"; [analysis_test](../../apps/server/test/tspec/analysis_test.exs): "the day is counted from the service's last answer about the item"; [ml_test](../../apps/server/test/tspec/ml_test.exs): "anything that isn't an answer about this input is an outage (I44)"; [backfill_test](../../apps/server/test/tspec/analysis/backfill_test.exs): "nightly, what's missing is queued behind new work; a job still waiting keeps its place" | M51, M52, M53, M54 |
