defmodule TSpec.Analysis.Backfill do
  @moduledoc """
  Which ready items need analysis jobs, for `mix tspec.ml.backfill` and the
  nightly `TSpec.Analysis.BackfillWorker`. Each mode returns
  `%{extract: ids, score: ids}`. A video that will be extracted isn't also
  listed to score: its extraction queues the score.

    * `:missing`: never extracted (videos), never scored, or not scored
      since the latest caption edit. Covers items from before ML was on, and
      jobs that gave up. Runs nightly.
    * `{:stale, info}`: made differently than the service would make them
      now (`info` is `TSpec.ML.info/0`'s body): frames from another image
      model, scores from other prompts or models.
    * `:errors`: videos whose extraction failed for good, worth another try
      once the cause (a provider change, an ffmpeg bug) is fixed.
    * `:rescore_all` and `:reextract_all`.
  """
  import Ecto.Query, warn: false

  alias TSpec.Analysis
  alias TSpec.Analysis.{ContentAnalysis, Extraction}
  alias TSpec.Content.Item
  alias TSpec.Repo

  @doc """
  Queues jobs for a mode's candidates at backfill priority, behind new items
  and edits, and returns how many of each. An item whose job is still
  waiting keeps that job (uniqueness, I42).
  """
  def queue(mode) do
    %{extract: extract, score: score} = candidates(mode)
    priority = Analysis.backfill_priority()
    Enum.each(extract, &(:ok = Analysis.enqueue_extract(&1, priority: priority)))
    Enum.each(score, &(:ok = Analysis.enqueue_score(&1, priority: priority)))
    %{extract: length(extract), score: length(score)}
  end

  def candidates(:missing) do
    extract =
      ids(
        from i in ready("short_video"),
          left_join: e in Extraction,
          on: e.content_id == i.id,
          where: is_nil(e.content_id)
      )

    score =
      ids(
        from i in scorable(),
          left_join: a in ContentAnalysis,
          on: a.content_id == i.id,
          where: is_nil(a.content_id) or a.generation < i.analysis_generation
      )

    %{extract: extract, score: score}
  end

  def candidates({:stale, %{"models" => models, "prompts_version" => prompts}}) do
    extract =
      ids(
        from i in ready("short_video"),
          join: e in Extraction,
          on: e.content_id == i.id,
          where: is_nil(e.error) and e.image_model != ^models["image"]
      )

    score =
      ids(
        from i in scorable(),
          join: a in ContentAnalysis,
          on: a.content_id == i.id,
          where:
            a.prompts_version != ^prompts or
              fragment("?->>'image'", a.models) != ^models["image"] or
              fragment("?->>'text'", a.models) != ^models["text"]
      )

    %{extract: extract, score: score -- extract}
  end

  def candidates(:errors) do
    extract =
      ids(
        from i in ready("short_video"),
          join: e in Extraction,
          on: e.content_id == i.id,
          where: not is_nil(e.error)
      )

    %{extract: extract, score: []}
  end

  def candidates(:rescore_all), do: %{extract: [], score: ids(scorable())}
  def candidates(:reextract_all), do: %{extract: ids(ready("short_video")), score: []}

  defp ready(kind), do: from(i in Item, where: i.status == "ready" and i.kind == ^kind)

  # Text posts, and videos that have been extracted (successfully or not).
  defp scorable do
    from i in Item,
      left_join: e in Extraction,
      on: e.content_id == i.id,
      where:
        i.status == "ready" and
          (i.kind == "text_post" or (i.kind == "short_video" and not is_nil(e.content_id)))
  end

  defp ids(query), do: query |> select([i], i.id) |> order_by([i], i.id) |> Repo.all()
end
