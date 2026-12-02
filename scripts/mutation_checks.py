#!/usr/bin/env python3
"""Mutation checks for the server's concurrency and security guards.

Each entry breaks one guard (a lock, a conditional UPDATE, a version check,
a client-side check), runs the tests that are supposed to catch it (ExUnit
for the server, Jest for the client, pytest for the ML service), and
restores the file. A guard
whose tests still pass is NOT CAUGHT: the test doesn't prove what
docs/review/concurrency.md says it proves.

The ids (M1, M2, ...) are cited in docs/review/ (concurrency.md, client.md,
ml-service.md), and
test/tspec/docs/review_packet_test.exs keeps the two in sync. When a guard's
code changes, update its pattern here; a pattern that no longer matches is
reported, not skipped.

Usage: make mutation-check, or python3 scripts/mutation_checks.py [M1 M5 ...]
Takes a few minutes; it isn't part of `make test`.

`--check-patterns` only checks that every pattern still matches its file
exactly once and that its test files exist, without running anything. It
takes well under a second, so `make test` and CI run it: a code change that
silently disables a mutation check fails at once, not at the next full run.
"""
import os
import re
import subprocess
import sys

ROOT = os.path.join(os.path.dirname(os.path.abspath(__file__)), "..")
APPS = {
    # app: (directory, test command)
    "server": (os.path.join(ROOT, "apps", "server"), ["mix", "test"]),
    "client": (os.path.join(ROOT, "apps", "client"), ["npx", "jest"]),
    # An inherited PYTHONPATH (a ROS install sets one) would load other
    # packages' pytest plugins.
    "ml": (
        os.path.join(ROOT, "services", "ml"),
        ["env", "-u", "PYTHONPATH", "uv", "run", "pytest", "-q", "-p", "no:cacheprovider"],
    ),
}

MUTATIONS = [
    ("M1 login attempt limit in the conditional UPDATE",
     "server",
     "lib/tspec/accounts.ex",
     "c.expires_at > ^now and\n          c.attempts < ^LoginCode.max_attempts(),",
     "c.expires_at > ^now,",
     ["test/tspec/accounts/login_code_concurrency_test.exs"]),
    ("M2 user row lock around the sign-in email cap",
     "server",
     "lib/tspec/accounts.ex",
     'select: u.id, lock: "FOR NO KEY UPDATE"',
     "select: u.id",
     ["test/tspec/accounts/login_code_concurrency_test.exs"]),
    ("M3 magic-link token bound to its email",
     "server",
     "lib/tspec/accounts.ex",
     "Repo.one(from [_token, user] in query, where: user.email == ^email)",
     "Repo.one(query)",
     ["test/tspec/accounts/api_login_test.exs"]),
    ("M4 sign-out disconnects the token's sockets",
     "server",
     "lib/tspec_web/controllers/auth_controller.ex",
     '    TSpecWeb.Endpoint.broadcast(TSpecWeb.UserSocket.id_for_token(token), "disconnect", %{})\n',
     "",
     ["test/tspec_web/channels/user_channel_test.exs"]),
    ("M5 :global registration (one session owner per cluster)",
     "server",
     "lib/tspec/feed/session.ex",
     "GenServer.start_link(__MODULE__, {scope, session_id, opts},\n      name: {:global, name(scope.user.id, session_id)}\n    )",
     "GenServer.start_link(__MODULE__, {scope, session_id, opts})",
     ["test/tspec/feed/session_cluster_test.exs"]),
    ("M6 per-user session cap (make_room)",
     "server",
     "lib/tspec/feed/session.ex",
     "|> Enum.take(max(length(sessions) - @max_sessions_per_user + 1, 0))",
     "|> Enum.take(0)",
     ["test/tspec/feed/session_test.exs"]),
    ("M7 stale settings broadcasts ignored",
     "server",
     "lib/tspec/feed/session.ex",
     "      when v > state.settings.version do",
     "      when is_integer(v) do",
     ["test/tspec/feed/session_test.exs"]),
    ("M8 refill merged only under the settings it ran with",
     "server",
     "lib/tspec/feed/session.ex",
     "defp apply_refill(%{settings: %{version: version}} = state, version, targeted, candidates) do",
     "defp apply_refill(state, _version, targeted, candidates) do",
     ["test/tspec/feed/session_test.exs"]),
    ("M9 crashed refill task is noticed (DOWN handler)",
     "server",
     "lib/tspec/feed/session.ex",
     "def handle_info({:DOWN, ref, :process, _pid, _reason}, %{refill_ref: ref} = state) do",
     "def handle_info({:DOWN, _ref, :process, _pid, _reason}, %{refill_ref: :never} = state) do",
     ["test/tspec/feed/session_test.exs"]),
    ("M10 delta-of-delta (each view applied once)",
     "server",
     "lib/tspec/feed/interests.ex",
     "delta = v.target_delta - v.applied_delta",
     "delta = v.target_delta",
     ["test/tspec/feed/interests_test.exs", "test/tspec/feed/interests_concurrency_test.exs"]),
    ("M11 per-user advisory lock in apply_dirty_views",
     "server",
     "lib/tspec/feed/interests.ex",
     "    Repo.transact(fn ->\n      lock_user!(user_id)\n\n      views =",
     "    Repo.transact(fn ->\n      views =",
     ["test/tspec/feed/interests_concurrency_test.exs"]),
    ("M12 FOR SHARE on the user row in Events.record",
     "server",
     "lib/tspec/events.ex",
     'select: u.non_personalized, lock: "FOR SHARE")',
     "select: u.non_personalized)",
     ["test/tspec/feed/interests_concurrency_test.exs"]),
    ("M13 user row lock in update_settings",
     "server",
     "lib/tspec/transparency.ex",
     'do: from(u in User, where: u.id == ^user_id, lock: "FOR NO KEY UPDATE") |> Repo.one!()',
     "do: from(u in User, where: u.id == ^user_id) |> Repo.one!()",
     ["test/tspec/feed/interests_concurrency_test.exs", "test/tspec/transparency_test.exs"]),
    ("M18 update_settings locks FOR NO KEY UPDATE, not FOR UPDATE",
     "server",
     "lib/tspec/transparency.ex",
     'do: from(u in User, where: u.id == ^user_id, lock: "FOR NO KEY UPDATE") |> Repo.one!()',
     'do: from(u in User, where: u.id == ^user_id, lock: "FOR UPDATE") |> Repo.one!()',
     ["test/tspec/feed/interests_concurrency_test.exs"]),
    ("M14 affinity jobs not deduplicated",
     "server",
     "lib/tspec/feed/affinity_worker.ex",
     "use Oban.Worker, queue: :affinity, max_attempts: 5",
     "use Oban.Worker, queue: :affinity, max_attempts: 5, unique: [period: 60, states: :all]",
     ["test/tspec/feed/interests_concurrency_test.exs"]),
    ("M15 impression ids checked against the caller",
     "server",
     "lib/tspec/events.ex",
     "      |> verify_impressions(scope)\n",
     "",
     ["test/tspec/feed/ranking_test.exs"]),
    ("M16 final_score is exactly the sum of the trace",
     "server",
     "lib/tspec/feed/ranker.ex",
     "      final_score: sum(contributions)\n",
     "      final_score: sum(contributions) + 1.0e-9\n",
     ["test/tspec/feed/ranker_test.exs"]),
    ("M17 provider event's conditional status change",
     "server",
     "lib/tspec/content.ex",
     'where: i.id == ^id and i.status == "processing", select: i)',
     "where: i.id == ^id, select: i)",
     ["test/tspec/content_test.exs"]),
    ("M29 hard-off reads raw label confidence, never a diluted share",
     "server",
     "lib/tspec/feed/ranker.ex",
     "        c >= @hard_off_threshold and blocked?(taxonomy[id], off, taxonomy)",
     "        c / max(length(labels), 1) >= @hard_off_threshold and blocked?(taxonomy[id], off, taxonomy)",
     ["test/tspec/feed/ranker_test.exs"]),
    ("M30 a re-rank ranks from the session's real position (explore slot spacing)",
     "server",
     "lib/tspec/feed/session.ex",
     "      start_position: length(state.served)\n",
     "      start_position: 0\n",
     ["test/tspec/feed/session_test.exs"]),
    ("M31 topics the client has shown count as known for explore slots",
     "server",
     "lib/tspec/feed/session.ex",
     "      &MapSet.union(&1, state.seen_topic_ids)\n",
     "      & &1\n",
     ["test/tspec/feed/session_test.exs"]),
    ("M32 sessions hear when the affinity worker applied views",
     "server",
     "lib/tspec/feed/affinity_worker.ex",
     "    if result.applied > 0, do: Transparency.broadcast_interests_changed(user_id, :learned)\n",
     "",
     ["test/tspec/feed/session_test.exs"]),
    ("M33 a forget re-ranks the live feed's tail",
     "server",
     "lib/tspec/feed/session.ex",
     "    state = if state.served != [], do: rerank_tail(state), else: state\n",
     "    state = if false, do: rerank_tail(state), else: state\n",
     ["test/tspec/feed/session_test.exs"]),
    ("M34 a stale learned profile is re-read before the next page",
     "server",
     "lib/tspec/feed/session.ex",
     "    state = refresh_if_stale(state)\n    page = next_items(state, limit)\n",
     "    page = next_items(state, limit)\n",
     ["test/tspec/feed/session_test.exs"]),
    ("M35 a refill's topics count as covered only once it lands",
     "server",
     "lib/tspec/feed/session.ex",
     "    %{state | refilling: settings.version, refill_ref: task.ref}\n",
     "    %{state | refilling: settings.version, refill_ref: task.ref, gathered_topic_ids: MapSet.union(state.gathered_topic_ids, targeted)}\n",
     ["test/tspec/feed/session_test.exs"]),
    ("M36 a session re-reads the labels of items whose labels_version moved",
     "server",
     "lib/tspec/feed/session.ex",
     "          versions[id] != state.cache[id].labels_version\n",
     "          false\n",
     ["test/tspec/feed/session_test.exs"]),
    ("M37 gathering reads an item's labels_version before its labels",
     "server",
     "lib/tspec/feed/candidates.ex",
     "    items = item_rows(ids)\n    if seam = opts[:before_labels], do: seam.()\n    labels = labels(ids)\n",
     "    labels = labels(ids)\n    if seam = opts[:before_labels], do: seam.()\n    items = item_rows(ids)\n",
     ["test/tspec/feed/session_test.exs"]),
    ("M38 orphaned jobs are rescued (Oban.Lifeline)",
     "server",
     "config/config.exs",
     "    {Oban.Lifeline, rescue_after: :timer.minutes(30)},\n",
     "",
     ["test/tspec/oban_config_test.exs"]),
    ("M39 the ML service refuses a second request instead of queueing it",
     "ml",
     "tspec_ml/limits.py",
     "if not self._lock.acquire(blocking=False):",
     "if not self._lock.acquire(blocking=True):",
     ["tests/test_busy.py"]),
    ("M40 the ML service checks every URL it fetches against the allowlist",
     "ml",
     "tspec_ml/media/fetch.py",
     "        url = self.check(url)\n",
     "        url = httpx.URL(url)\n",
     ["tests/test_hls.py", "tests/test_extract.py"]),
    ("M41 ffmpeg only sees segments in a container their first bytes show",
     "ml",
     "tspec_ml/media/hls.py",
     "    if not ok:\n",
     "    if False:\n",
     ["tests/test_hls.py"]),
    ("M42 a handle's pattern runs to the end of the string (\\z, not $)",
     "server",
     "lib/tspec/accounts/user.ex",
     "@handle_format ~r/\\A[a-z0-9_]{3,30}\\z/",
     "@handle_format ~r/^[a-z0-9_]{3,30}$/",
     ["test/tspec_web/controllers/text_limits_test.exs"]),
    ("M43 text limits cap bytes as well as characters",
     "server",
     "lib/tspec/text_limit.ex",
     "    |> validate_length(field, max: max * @bytes_per_grapheme, count: :bytes)\n",
     "",
     ["test/tspec_web/controllers/text_limits_test.exs"]),
    ("M44 a model file is kept only if its sha256 matches the pin",
     "ml",
     "tspec_ml/models.py",
     "    return path.stat().st_size == spec.size and sha256_of(path) == spec.sha256\n",
     "    return path.stat().st_size == spec.size\n",
     ["tests/test_models.py"]),
    ("M45 a score is stored only if the item's inputs haven't changed since it read them",
     "server",
     "lib/tspec/analysis.ex",
     "      %{generation: ^generation} ->\n",
     "      %{generation: _} ->\n",
     ["test/tspec/analysis_test.exs"]),
    ("M46 nothing is stored for a removed item",
     "server",
     "lib/tspec/analysis.ex",
     "        %{status: \"ready\"} ->\n",
     "        %{status: _} ->\n",
     ["test/tspec/analysis_test.exs"]),
    ("M47 an analysis write locks the item, so a removal waits for it",
     "server",
     "lib/tspec/analysis.ex",
     "          lock: \"FOR NO KEY UPDATE\",\n",
     "",
     ["test/tspec/analysis_concurrency_test.exs"]),
    ("M48 a running score job never absorbs a newer one",
     "server",
     "lib/tspec/analysis/score_worker.ex",
     "      states: [:available, :scheduled, :retryable, :suspended]\n",
     "      states: [:available, :scheduled, :executing, :retryable, :suspended]\n",
     ["test/tspec/analysis_test.exs"]),
    ("M49 Phoenix waits longer for the ML service than the deadline it sends",
     "server",
     "lib/tspec/ml.ex",
     "  @grace_ms 30_000\n",
     "  @grace_ms 0\n",
     ["test/tspec/ml_test.exs"]),
    ("M50 a stale score queues a fresh one",
     "server",
     "lib/tspec/analysis.ex",
     "        enqueue_score(content_id, opts)\n        :stale\n",
     "        :stale\n",
     ["test/tspec/analysis_test.exs"]),
    ("M51 an outage of the ML service never uses up an extraction's attempts",
     "server",
     "lib/tspec/analysis/extract_worker.ex",
     "        {:error, :unavailable, code} ->\n          Waiting.snooze(job, code)\n",
     "        {:error, :unavailable, code} ->\n          {:error, code}\n",
     ["test/tspec/analysis_test.exs"]),
    ("M52 a wrong media-host allowlist is never stored as the video's error",
     "server",
     "lib/tspec/ml.ex",
     "    frame_model_mismatch\n",
     "    frame_model_mismatch media_url_not_allowed\n",
     ["test/tspec/ml_test.exs", "test/tspec/analysis_test.exs"]),
    ("M53 a job waiting for the ML service gives up after a day, not never",
     "server",
     "lib/tspec/analysis/waiting.ex",
     "    waited = DateTime.diff(now, since(job) || mark(job, now))\n",
     "    waited = DateTime.diff(now, since(job) || now)\n",
     ["test/tspec/analysis_test.exs"]),
    ("M54 the day an ML job waits is counted from the service's last answer about the item",
     "server",
     "lib/tspec/analysis/waiting.ex",
     "    with ^attempt <- meta[\"waiting_attempt\"],\n",
     "    with ^attempt <- attempt,\n",
     ["test/tspec/analysis_test.exs"]),
    ("M27 the socket's origin check accepts CLIENT_URL's origin",
     "server",
     "config/runtime.exs",
     'check_origin: ["https://" <> host, client_origin],',
     'check_origin: ["https://" <> host],',
     ["test/tspec/prod_config_test.exs"]),
    ("M28 the /live socket is mounted only with the dev routes",
     "server",
     "lib/tspec_web/endpoint.ex",
     "  if Application.compile_env(:tspec, :dev_routes) do\n    socket \"/live\"",
     "  if true do\n    socket \"/live\"",
     ["test/tspec/prod_config_test.exs"]),
    ("M19 a re-rank push no newer than the held revision is dropped",
     "client",
     "src/lib/for-you-state.ts",
     "push.rev <= state.rev",
     "push.rev < state.rev",
     ["src/lib/__tests__/for-you-state.test.ts"]),
    ("M20 a re-rank never replaces the item on screen",
     "client",
     "src/lib/for-you-state.ts",
     "Math.max(anchor, current)",
     "anchor",
     ["src/lib/__tests__/for-you-state.test.ts"]),
    ("M21 a page never adds a video the list already holds",
     "client",
     "src/lib/for-you-state.ts",
     "!impressions.has(i.impression_id) && !content.has(i.id)",
     "!impressions.has(i.impression_id)",
     ["src/lib/__tests__/for-you-state.test.ts"]),
    ("M22 a failed event batch is put back, not lost",
     "client",
     "src/lib/event-queue.ts",
     "this.buffer.unshift(...batch);",
     "",
     ["src/lib/__tests__/event-queue.test.ts"]),
    ("M23 one event queue per signed-in token",
     "client",
     "src/lib/events.tsx",
     "  }, [token]);",
     "    // eslint-disable-next-line react-hooks/exhaustive-deps\n  }, []);",
     ["src/lib/__tests__/events.test.tsx"]),
    ("M24 queued events are sent before sign-out revokes the token",
     "client",
     "src/lib/events.tsx",
     "if (queue) return beforeSignOut(() => queue.flushAll());",
     "if (queue) return undefined;",
     ["src/lib/__tests__/events.test.tsx"]),
    ("M25 only a 401 drops the stored session",
     "client",
     "src/lib/session.tsx",
     "if (e instanceof ApiError && e.status === 401) return 'rejected';",
     "return 'rejected';",
     ["src/lib/__tests__/session.test.tsx"]),
    ("M26 before-sign-out work runs before the token is revoked",
     "client",
     "src/lib/session.tsx",
     "const work = [...beforeSignOutWork.current].map((fn) => fn().catch(() => undefined));",
     "const work: Promise<unknown>[] = [];",
     ["src/lib/__tests__/session.test.tsx"]),
]


def check_patterns():
    problems = 0
    for name, app, path, old, new, tests in MUTATIONS:
        cwd, _command = APPS[app]
        count = open(os.path.join(cwd, path)).read().count(old)
        if count != 1:
            print(f"{name}: PATTERN NOT FOUND ({count} matches in {app}/{path})")
            problems += 1
        if old == new:
            print(f"{name}: the mutation changes nothing")
            problems += 1
        for test in tests:
            if not os.path.exists(os.path.join(cwd, test)):
                print(f"{name}: test file missing ({app}/{test})")
                problems += 1
    print(f"{len(MUTATIONS)} mutation patterns checked, {problems} problem(s)")
    return problems


def run(selected):
    problems = 0
    for name, app, path, old, new, tests in MUTATIONS:
        if selected and name.split()[0] not in selected:
            continue
        cwd, command = APPS[app]
        path = os.path.join(cwd, path)
        original = open(path).read()
        if original.count(old) != 1:
            print(f"{name}: PATTERN NOT FOUND ({original.count(old)} matches)")
            problems += 1
            continue
        open(path, "w").write(original.replace(old, new))
        try:
            proc = subprocess.run([*command, *tests], cwd=cwd, capture_output=True, text=True)
        finally:
            open(path, "w").write(original)
        out = proc.stdout + proc.stderr
        result = re.findall(r"Result: .*|Tests: .*|^\d+ (?:failed|passed)[^\n]*", out, re.M)
        # ExUnit: "  1) test name (Module)"; Jest: "  ● Suite › name".
        failed = re.findall(r"^\s+\d+\) (?:test|property) (.+?) \(", out, re.M)
        failed += re.findall(r"^\s+● (?!Console)(.+? › .+)$", out, re.M)
        # pytest: "FAILED tests/test_x.py::test_name - ...".
        failed += re.findall(r"^FAILED \S+::(\S+)", out, re.M)
        if not failed:
            problems += 1
        caught = "CAUGHT" if failed else "NOT CAUGHT"
        print(f"{name}: {caught} | {result[-1] if result else 'no result'} | {'; '.join(failed[:3])}")
    return problems


if __name__ == "__main__":
    args = sys.argv[1:]
    if args == ["--check-patterns"]:
        sys.exit(1 if check_patterns() else 0)
    sys.exit(1 if run(set(args)) else 0)
