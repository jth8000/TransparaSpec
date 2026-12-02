defmodule TSpec.AnalysisTest do
  @moduledoc """
  The analysis pipeline (ADR 0016) against a stubbed ML service that answers
  with its own contract examples. Guards that need real concurrent
  transactions are in `analysis_concurrency_test.exs`.
  """
  use TSpec.DataCase, async: true
  use Oban.Testing, repo: TSpec.Repo

  import TSpec.AccountsFixtures
  import TSpec.ContentFixtures

  alias TSpec.{Accounts, Analysis, Content, ML}

  alias TSpec.Analysis.{
    Backfill,
    ContentAnalysis,
    Embedding,
    ExtractWorker,
    Extraction,
    Frame,
    ScoreWorker,
    Waiting
  }

  alias TSpec.Content.{ContentTopic, Item}

  @contract Path.expand("../../../../services/ml/contract", __DIR__)

  defp contract(name), do: @contract |> Path.join(name) |> File.read!() |> Jason.decode!()

  # Answers each path with `{status, body}` (or a function of the request
  # body), and sends the test what was asked.
  defp stub_ml(routes) do
    parent = self()

    Req.Test.stub(ML, fn conn ->
      {:ok, raw, conn} = Plug.Conn.read_body(conn)
      request = Jason.decode!(raw)
      send(parent, {:ml, conn.request_path, request})

      {status, body} =
        case Map.fetch!(routes, conn.request_path) do
          fun when is_function(fun, 1) -> fun.(request)
          answer -> answer
        end

      conn |> Plug.Conn.put_status(status) |> Req.Test.json(body)
    end)
  end

  defp extracted, do: {200, contract("extract_video.response.json")}
  defp scored, do: {200, contract("score.response.json")}

  defp clear_jobs, do: Repo.delete_all(Oban.Job)

  defp stored(id) do
    %{
      extraction: Repo.get(Extraction, id),
      frames: Repo.all(from f in Frame, where: f.content_id == ^id, order_by: f.idx),
      analysis: Repo.get(ContentAnalysis, id),
      embeddings: Repo.all(from e in Embedding, where: e.content_id == ^id, order_by: e.kind)
    }
  end

  defp generation(id), do: Repo.get!(Item, id).analysis_generation

  setup do
    %{user: user_fixture()}
  end

  describe "a video" do
    test "is extracted when it's ready, then scored, and everything is stored", %{user: user} do
      video = ready_video_fixture(user, caption: "Pasta night")
      assert_enqueued(worker: ExtractWorker, args: %{content_id: video.id}, priority: 0)
      stub_ml(%{"/v1/extract/video" => extracted(), "/v1/score" => scored()})

      assert :ok = perform_job(ExtractWorker, %{content_id: video.id})
      assert_received {:ml, "/v1/extract/video", request}

      assert request["media_url"] ==
               "http://localhost:4002/dev_media/#{video.short_video.playback_id}/index.m3u8"

      assert request["duration_ms"] == 2000

      example = contract("extract_video.response.json")
      %{extraction: extraction, frames: frames} = stored(video.id)
      assert extraction.transcript == example["transcript"]["text"]
      assert extraction.transcriber_model == example["transcript"]["model"]
      assert extraction.image_model == example["frames"]["model"]
      assert extraction.error == nil
      assert Enum.map(frames, & &1.timestamp_ms) == example["frames"]["timestamps_ms"]
      assert_enqueued(worker: ScoreWorker, args: %{content_id: video.id})

      assert :ok = perform_job(ScoreWorker, %{content_id: video.id})
      assert_received {:ml, "/v1/score", score}
      assert score["caption"] == "Pasta night"
      assert score["transcript"] == example["transcript"]["text"]
      assert score["frames"]["model"] == example["frames"]["model"]

      # Stored at float16, so within its precision of what the service sent.
      for {sent, original} <-
            Enum.zip(score["frames"]["embeddings"], example["frames"]["embeddings"]),
          {a, b} <- Enum.zip(sent, original) do
        assert_in_delta a, b, 1.0e-3
      end

      response = contract("score.response.json")
      %{analysis: analysis, embeddings: embeddings} = stored(video.id)
      assert analysis.generation == 0
      assert analysis.raw_scores == response["raw_scores"]
      assert analysis.prompts_version == response["prompts_version"]
      assert analysis.models == response["models"]

      assert Enum.map(embeddings, & &1.kind) ==
               response["text_embeddings"] |> Map.keys() |> Enum.sort()

      assert Enum.all?(embeddings, &(&1.model == response["models"]["text"]))
    end

    test "that can't be decoded keeps the error and is still scored, on its caption", %{
      user: user
    } do
      video = ready_video_fixture(user, caption: "Pasta night")

      stub_ml(%{
        "/v1/extract/video" => {422, %{error: "media_decode_failed", detail: "ffmpeg: …"}},
        "/v1/score" => scored()
      })

      assert {:cancel, "media_decode_failed"} =
               perform_job(ExtractWorker, %{content_id: video.id})

      assert %{extraction: %{error: "media_decode_failed"}, frames: []} = stored(video.id)

      assert :ok = perform_job(ScoreWorker, %{content_id: video.id})
      assert_received {:ml, "/v1/score", score}
      assert score["caption"] == "Pasta night"
      refute score["transcript"]
      refute Map.has_key?(score, "frames")
    end

    test "is tried again after a failure, minutes later, and its last attempt's error is kept",
         %{user: user} do
      video = ready_video_fixture(user)
      stub_ml(%{"/v1/extract/video" => {500, %{error: "media_tool_killed"}}})

      assert {:error, "media_tool_killed"} = perform_job(ExtractWorker, %{content_id: video.id})
      assert stored(video.id).extraction == nil
      assert ExtractWorker.backoff(%Oban.Job{attempt: 1}) == 5 * 60
      assert ExtractWorker.backoff(%Oban.Job{attempt: 2}) == 10 * 60

      assert {:cancel, "media_tool_killed"} =
               perform_job(ExtractWorker, %{content_id: video.id}, attempt: 3)

      assert stored(video.id).extraction.error == "media_tool_killed"
    end

    test "whose frames came from another image model is extracted again", %{user: user} do
      video = ready_video_fixture(user)
      stub_ml(%{"/v1/extract/video" => extracted()})
      :ok = perform_job(ExtractWorker, %{content_id: video.id})
      clear_jobs()

      stub_ml(%{"/v1/score" => {409, %{error: "frame_model_mismatch"}}})
      assert {:cancel, "frame_model_mismatch"} = perform_job(ScoreWorker, %{content_id: video.id})
      assert_enqueued(worker: ExtractWorker, args: %{content_id: video.id})
    end

    test "isn't scored before it's extracted: its extraction queues the score", %{user: user} do
      video = ready_video_fixture(user)
      assert {:skip, :not_extracted} = Analysis.score_inputs(video.id)
      assert :ok = perform_job(ScoreWorker, %{content_id: video.id})
      refute_received {:ml, _, _}
    end
  end

  describe "a text post" do
    test "is scored when it's created, from its caption and body", %{user: user} do
      post = text_post_fixture(user, caption: "Weeknight dinners", body: "Pasta, three ways")
      assert_enqueued(worker: ScoreWorker, args: %{content_id: post.id})
      refute_enqueued(worker: ExtractWorker)
      stub_ml(%{"/v1/score" => scored()})

      assert :ok = perform_job(ScoreWorker, %{content_id: post.id})
      assert_received {:ml, "/v1/score", score}
      assert %{"caption" => "Weeknight dinners", "body" => "Pasta, three ways"} = score
      refute Map.has_key?(score, "frames")
      assert stored(post.id).analysis.generation == 0
    end
  end

  test "busy snoozes for at least the service's Retry-After, without using up an attempt", %{
    user: user
  } do
    post = text_post_fixture(user)

    Req.Test.stub(ML, fn conn ->
      conn
      |> Plug.Conn.put_resp_header("retry-after", "7")
      |> Plug.Conn.put_status(503)
      |> Req.Test.json(%{error: "busy"})
    end)

    assert %{snoozed: 1} = Oban.drain_queue(queue: :ml)
    job = Repo.one!(from j in Oban.Job, where: j.worker == "TSpec.Analysis.ScoreWorker")
    assert job.state == "scheduled"
    assert DateTime.diff(job.scheduled_at, DateTime.utc_now()) in 6..7
    assert job.max_attempts - job.attempt == ScoreWorker.__opts__()[:max_attempts]
    assert job.args == %{"content_id" => post.id}
  end

  describe "waiting for the service (I44)" do
    defp down(reason \\ :econnrefused),
      do: Req.Test.stub(ML, &Req.Test.transport_error(&1, reason))

    defp make_due(job) do
      Repo.update_all(from(j in Oban.Job, where: j.id == ^job.id),
        set: [state: "available", scheduled_at: DateTime.utc_now()]
      )
    end

    test "an outage that outlasts every attempt records nothing, and the job carries on after it",
         %{user: user} do
      video = ready_video_fixture(user)
      job = Repo.one!(from j in Oban.Job, where: j.worker == "TSpec.Analysis.ExtractWorker")
      down()

      # Each round, the job finds the service down and snoozes: more rounds
      # than it has attempts.
      rounds = ExtractWorker.__opts__()[:max_attempts] + 2

      since =
        for round <- 1..rounds, reduce: nil do
          since ->
            assert %{snoozed: 1} = Oban.drain_queue(queue: :ml)
            job = Repo.reload!(job)
            assert %{state: "scheduled", attempt: 0} = job
            assert job.meta["snoozed"] == round
            # The wait is measured from the first time it found it down.
            assert since in [nil, job.meta["waiting_since"]]
            make_due(job)
            job.meta["waiting_since"]
        end

      assert since
      assert stored(video.id).extraction == nil

      stub_ml(%{"/v1/extract/video" => extracted(), "/v1/score" => scored()})
      assert %{success: 2} = Oban.drain_queue(queue: :ml, with_recursion: true)
      assert %{extraction: %{error: nil}, analysis: %ContentAnalysis{}} = stored(video.id)
    end

    test "the day is counted from the service's last answer about the item", %{user: user} do
      post = text_post_fixture(user)
      job = Repo.one!(from j in Oban.Job, where: j.worker == "TSpec.Analysis.ScoreWorker")
      down()
      assert %{snoozed: 1} = Oban.drain_queue(queue: :ml)
      assert %{"waiting_attempt" => 1} = Repo.reload!(job).meta

      # It waits most of a day, then the service answers: a failure.
      a_day_ago = DateTime.utc_now() |> DateTime.add(-1, :day) |> DateTime.to_iso8601()

      Repo.update_all(from(j in Oban.Job, where: j.id == ^job.id),
        set: [meta: %{"waiting_since" => a_day_ago, "waiting_attempt" => 1}]
      )

      make_due(job)
      stub_ml(%{"/v1/score" => {500, %{error: "internal"}}})
      assert %{failure: 1} = Oban.drain_queue(queue: :ml)

      # Then another outage: the next attempt starts its own wait.
      make_due(job)
      down()
      assert %{snoozed: 1} = Oban.drain_queue(queue: :ml)
      job = Repo.reload!(job)
      assert %{state: "scheduled", attempt: 1} = job
      assert job.meta["waiting_attempt"] == 2
      assert job.meta["waiting_since"] > a_day_ago
      assert stored(post.id).analysis == nil
    end

    test "a wrong allowlist is the deployment's problem, not the video's", %{user: user} do
      video = ready_video_fixture(user)
      stub_ml(%{"/v1/extract/video" => {400, contract("error.media_url_not_allowed.json")}})

      assert {:snooze, _} =
               perform_job(ExtractWorker, %{content_id: video.id}, attempt: 3, max_attempts: 3)

      assert stored(video.id).extraction == nil
    end

    test "a job gives up after a day of waiting, still recording nothing, for the backfill to find",
         %{user: user} do
      video = ready_video_fixture(user)
      post = text_post_fixture(user)
      down({:tls_alert, {:handshake_failure, ~c"received SERVER ALERT: Handshake Failure"}})
      a_day_ago = DateTime.utc_now() |> DateTime.add(-1, :day) |> DateTime.to_iso8601()

      for {worker, item} <- [{ExtractWorker, video}, {ScoreWorker, post}] do
        assert {:cancel, "gave_up_waiting: transport_error"} =
                 perform_job(worker, %{content_id: item.id},
                   meta: %{waiting_since: a_day_ago, waiting_attempt: 1}
                 )
      end

      assert stored(video.id) == %{extraction: nil, frames: [], analysis: nil, embeddings: []}
      assert stored(post.id).analysis == nil
      assert %{extract: [video.id], score: [post.id]} == Backfill.candidates(:missing)
    end

    test "a score waits too, even on its last attempt", %{user: user} do
      post = text_post_fixture(user)
      stub_ml(%{"/v1/score" => {401, %{error: "unauthorized"}}})

      assert {:snooze, 5} =
               perform_job(ScoreWorker, %{content_id: post.id}, attempt: 5, max_attempts: 5)
    end

    test "the wait is as long as the job has waited, from 5 s or Retry-After up to 15 minutes" do
      assert Waiting.wait_s(0, 0) == 5
      assert Waiting.wait_s(0, 7) == 7
      assert Waiting.wait_s(40, 7) == 40
      assert Waiting.wait_s(3600, 0) == 15 * 60
      assert Waiting.wait_s(3600, 30) == 15 * 60
    end
  end

  test "shadow mode: labels from the service are kept on the analysis, never written as topic labels",
       %{user: user} do
    post = text_post_fixture(user, topics: ["cooking"])

    labeled =
      Map.put(contract("score.response.json"), "labels", [%{slug: "pasta", confidence: 0.9}])

    stub_ml(%{"/v1/score" => {200, labeled}})

    assert :ok = perform_job(ScoreWorker, %{content_id: post.id})
    assert [%{"slug" => "pasta"}] = stored(post.id).analysis.labels

    assert ["creator"] ==
             Repo.all(
               from ct in ContentTopic, where: ct.content_id == ^post.id, select: ct.source
             )
  end

  describe "stale work is discarded (docs/review/concurrency.md)" do
    test "a score made before a caption edit isn't stored; the item is scored again (I40)", %{
      user: user
    } do
      post = text_post_fixture(user, caption: "before")
      {:ok, inputs} = Analysis.score_inputs(post.id)

      {:ok, _} = Content.update_item(Accounts.scope_for_user(user), post.id, %{caption: "after"})
      assert generation(post.id) == inputs.generation + 1
      # The edit queued a score; this checks the stale job queues one itself.
      clear_jobs()

      assert {:ok, :stale} =
               Analysis.store_analysis(
                 post.id,
                 inputs.generation,
                 contract("score.response.json")
               )

      assert stored(post.id).analysis == nil
      assert_enqueued(worker: ScoreWorker, args: %{content_id: post.id})

      {:ok, fresh} = Analysis.score_inputs(post.id)
      assert fresh.texts.caption == "after"

      assert {:ok, :stored} =
               Analysis.store_analysis(post.id, fresh.generation, contract("score.response.json"))
    end

    test "nothing is stored for a removed item, and removal deletes what was (I41)", %{user: user} do
      scope = Accounts.scope_for_user(user)
      video = ready_video_fixture(user)

      {:ok, :stored} =
        Analysis.store_extraction(video.id, contract("extract_video.response.json"))

      {:ok, inputs} = Analysis.score_inputs(video.id)

      {:ok, :stored} =
        Analysis.store_analysis(video.id, inputs.generation, contract("score.response.json"))

      assert %{extraction: %{}, frames: [_ | _], analysis: %{}, embeddings: [_ | _]} =
               stored(video.id)

      :ok = Content.remove_item(scope, video.id)
      assert %{extraction: nil, frames: [], analysis: nil, embeddings: []} = stored(video.id)

      # A job that read its inputs before the removal finishes after it.
      assert {:ok, :removed} =
               Analysis.store_extraction(video.id, contract("extract_video.response.json"))

      assert {:ok, :removed} =
               Analysis.store_analysis(
                 video.id,
                 inputs.generation,
                 contract("score.response.json")
               )

      assert {:ok, :removed} = Analysis.store_extraction_error(video.id, "media_decode_failed")
      assert %{extraction: nil, frames: [], analysis: nil, embeddings: []} = stored(video.id)
    end

    test "only a job that hasn't started absorbs a duplicate (I42)", %{user: user} do
      post = text_post_fixture(user)

      jobs = fn ->
        Repo.all(from j in Oban.Job, where: j.worker == "TSpec.Analysis.ScoreWorker")
      end

      assert [waiting] = jobs.()

      :ok = Analysis.enqueue_score(post.id)
      assert [^waiting] = jobs.()

      # Once it runs, it may already have read the old inputs: a new
      # request gets a job of its own.
      Repo.update_all(from(j in Oban.Job, where: j.id == ^waiting.id), set: [state: "executing"])
      :ok = Analysis.enqueue_score(post.id)
      assert length(jobs.()) == 2
    end

    test "an edit's job takes priority over a waiting backfill job, never the reverse", %{
      user: user
    } do
      post = text_post_fixture(user)
      clear_jobs()
      priority = fn -> Repo.one!(from j in Oban.Job, select: j.priority) end

      :ok = Analysis.enqueue_score(post.id, priority: Analysis.backfill_priority())
      assert priority.() == 9
      :ok = Analysis.enqueue_score(post.id)
      assert priority.() == 0
      :ok = Analysis.enqueue_score(post.id, priority: Analysis.backfill_priority())
      assert priority.() == 0
    end
  end

  describe "edits" do
    test "a caption edit bumps the generation and queues a score; a topics edit doesn't", %{
      user: user
    } do
      scope = Accounts.scope_for_user(user)
      post = text_post_fixture(user, caption: "one")
      clear_jobs()

      {:ok, _} = Content.update_item(scope, post.id, %{topics: ["cooking"]})
      assert generation(post.id) == 0
      refute_enqueued(worker: ScoreWorker)

      {:ok, _} = Content.update_item(scope, post.id, %{caption: "two"})
      assert generation(post.id) == 1
      assert_enqueued(worker: ScoreWorker, args: %{content_id: post.id})
    end

    test "a video's caption edit waits for its extraction, which queues the score", %{user: user} do
      scope = Accounts.scope_for_user(user)
      video = ready_video_fixture(user, caption: "one")
      clear_jobs()

      {:ok, _} = Content.update_item(scope, video.id, %{caption: "two"})
      assert generation(video.id) == 1
      refute_enqueued(worker: ScoreWorker)

      {:ok, :stored} =
        Analysis.store_extraction(video.id, contract("extract_video.response.json"))

      assert_enqueued(worker: ScoreWorker, args: %{content_id: video.id})
      clear_jobs()

      {:ok, _} = Content.update_item(scope, video.id, %{caption: "three"})
      assert_enqueued(worker: ScoreWorker, args: %{content_id: video.id})
    end
  end

  test "each job may run longer than it waits for the service (I43)" do
    assert ExtractWorker.timeout(%Oban.Job{}) > ML.max_receive_timeout_ms()
    assert ScoreWorker.timeout(%Oban.Job{}) > ML.receive_timeout_ms(ML.score_deadline_ms())
  end
end
