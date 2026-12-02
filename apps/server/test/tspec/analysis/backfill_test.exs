defmodule TSpec.Analysis.BackfillTest do
  use TSpec.DataCase, async: true
  use Oban.Testing, repo: TSpec.Repo

  import TSpec.AccountsFixtures
  import TSpec.ContentFixtures

  alias TSpec.Analysis
  alias TSpec.Analysis.{Backfill, BackfillWorker, ContentAnalysis, Extraction}

  @contract Path.expand("../../../../../services/ml/contract", __DIR__)

  defp contract(name), do: @contract |> Path.join(name) |> File.read!() |> Jason.decode!()

  defp scored(id) do
    {:ok, inputs} = Analysis.score_inputs(id)

    {:ok, :stored} =
      Analysis.store_analysis(id, inputs.generation, contract("score.response.json"))
  end

  setup do
    user = user_fixture()
    extracted = contract("extract_video.response.json")

    # Never analyzed.
    fresh_post = text_post_fixture(user)
    fresh_video = ready_video_fixture(user)

    # Extracted and scored with what the service uses now.
    current = ready_video_fixture(user)
    {:ok, :stored} = Analysis.store_extraction(current.id, extracted)
    scored(current.id)

    # Extraction failed for good; never scored.
    failed = ready_video_fixture(user)
    {:ok, :stored} = Analysis.store_extraction_error(failed.id, "media_decode_failed")

    # Scored with old prompts.
    old_prompts = text_post_fixture(user)
    scored(old_prompts.id)

    Repo.update_all(from(a in ContentAnalysis, where: a.content_id == ^old_prompts.id),
      set: [prompts_version: "older"]
    )

    # Frames from an older image model (and so scored with it too).
    old_frames = ready_video_fixture(user)
    {:ok, :stored} = Analysis.store_extraction(old_frames.id, extracted)
    scored(old_frames.id)

    Repo.update_all(from(e in Extraction, where: e.content_id == ^old_frames.id),
      set: [image_model: "older-image-model"]
    )

    Repo.update_all(from(a in ContentAnalysis, where: a.content_id == ^old_frames.id),
      set: [
        models: %{
          "image" => "older-image-model",
          "text" => contract("score.response.json")["models"]["text"]
        }
      ]
    )

    # Scored, then its caption was edited, and that score's job gave up.
    edited = text_post_fixture(user)
    scored(edited.id)
    scope = TSpec.Accounts.scope_for_user(user)
    {:ok, _} = TSpec.Content.update_item(scope, edited.id, %{caption: "edited"})

    # Removed: never listed.
    removed = text_post_fixture(user)
    :ok = TSpec.Content.remove_item(TSpec.Accounts.scope_for_user(user), removed.id)

    %{
      fresh_post: fresh_post.id,
      fresh_video: fresh_video.id,
      current: current.id,
      failed: failed.id,
      old_prompts: old_prompts.id,
      old_frames: old_frames.id,
      edited: edited.id
    }
  end

  test "missing: never extracted, never scored, or not scored since an edit", ids do
    assert Backfill.candidates(:missing) == %{
             extract: [ids.fresh_video],
             # The fresh video is scored after its extraction.
             score: Enum.sort([ids.fresh_post, ids.failed, ids.edited])
           }
  end

  test "nightly, what's missing is queued behind new work; a job still waiting keeps its place",
       ids do
    {Oban.Plugins.Cron, cron} =
      List.keyfind(Application.fetch_env!(:tspec, Oban)[:plugins], Oban.Plugins.Cron, 0)

    assert {"30 4 * * *", BackfillWorker} in cron[:crontab]

    # Every job the setup queued is gone (it gave up waiting, say), except
    # the fresh post's.
    Repo.delete_all(
      from j in Oban.Job, where: fragment("?->>'content_id'", j.args) != ^ids.fresh_post
    )

    assert :ok = perform_job(BackfillWorker, %{})

    jobs =
      Repo.all(
        from j in Oban.Job,
          select: {j.worker, fragment("?->>'content_id'", j.args), j.priority}
      )

    assert Enum.sort(jobs) ==
             Enum.sort([
               {"TSpec.Analysis.ExtractWorker", ids.fresh_video, 9},
               {"TSpec.Analysis.ScoreWorker", ids.fresh_post, 0},
               {"TSpec.Analysis.ScoreWorker", ids.failed, 9},
               {"TSpec.Analysis.ScoreWorker", ids.edited, 9}
             ])
  end

  test "stale: made with other models or prompts than the service uses now", ids do
    # The old frames are extracted again, which scores them again too.
    assert Backfill.candidates({:stale, contract("health.response.json")}) == %{
             extract: [ids.old_frames],
             score: [ids.old_prompts]
           }
  end

  test "errors: videos whose extraction failed for good", ids do
    assert Backfill.candidates(:errors) == %{extract: [ids.failed], score: []}
  end

  test "all: everything ready, and only what can be scored now", ids do
    videos = Enum.sort([ids.fresh_video, ids.current, ids.failed, ids.old_frames])
    assert Backfill.candidates(:reextract_all) == %{extract: videos, score: []}

    scorable =
      Enum.sort([
        ids.fresh_post,
        ids.current,
        ids.failed,
        ids.old_prompts,
        ids.old_frames,
        ids.edited
      ])

    assert Backfill.candidates(:rescore_all) == %{extract: [], score: scorable}
  end
end
