defmodule TSpec.Analysis do
  @moduledoc """
  Content analysis (ADR 0016): what the ML service makes of each ready item,
  stored for later. **Shadow mode:** raw scores are stored, labels are not,
  and nothing here writes `content_topics`.

  Two steps, each an Oban job on the `ml` queue, which runs one at a time:

    * **Extraction**, for videos (`ExtractWorker`): the service fetches the
      media from the provider and returns a transcript and frame embeddings.
      They're kept, so the item can be re-scored without the video.
    * **Scoring** (`ScoreWorker`): from the caption, body, transcript and
      stored frames, raw per-topic scores and text embeddings. It's cheap,
      so it runs again after a caption edit or a change of prompts.

  Stale work is discarded, never merged (docs/review/concurrency.md):

    * **I40.** A caption edit bumps `content_items.analysis_generation` in
      its own transaction. A score job reads it with its inputs and stores
      its result only if it hasn't moved. If it has, the job queues a fresh
      score instead: the edit queued one too, but it may have been
      collapsed into this very job before this job started reading.
    * **I41.** Nothing is stored for an item that has been removed. Each
      write locks the item (`FOR NO KEY UPDATE`) and checks its status; the
      removal's own `UPDATE` waits for that lock, then deletes everything
      in its transaction (`delete_for/1`).
    * **I42.** A job is a duplicate only of one that hasn't started yet, so
      the fresh score queued by an edit, or by a stale job, is never folded
      into a job that already read the old inputs.

  A video's extraction is guarded only against removal: its media never
  changes.
  """
  import Ecto.Query, warn: false

  alias TSpec.{ML, Repo, Video}
  alias TSpec.Analysis.{ContentAnalysis, Embedding, ExtractWorker, Extraction, Frame, ScoreWorker}
  alias TSpec.Content.{Item, ShortVideo, TextPost}

  # Edits and new items first; backfill waits behind them.
  @interactive 0
  @backfill 9

  def backfill_priority, do: @backfill

  ## Queueing

  @doc """
  Queues an extraction (a video). Runs inside the caller's transaction, so
  the job exists only if what prompted it commits. Does nothing when ML is
  off.
  """
  def enqueue_extract(content_id, opts \\ []), do: enqueue(ExtractWorker, content_id, opts)

  @doc "Queues a score job. As `enqueue_extract/2`."
  def enqueue_score(content_id, opts \\ []), do: enqueue(ScoreWorker, content_id, opts)

  defp enqueue(worker, content_id, opts) do
    if ML.enabled?() do
      priority = Keyword.get(opts, :priority) || @interactive
      # An edit's job takes a waiting backfill job's place in the queue; a
      # backfill job never pushes a waiting edit back.
      replace = if priority == @interactive, do: [replace: replace_priority()], else: []

      %{content_id: content_id}
      |> worker.new([priority: priority] ++ replace)
      |> Oban.insert!()
    end

    :ok
  end

  defp replace_priority,
    do: [available: [:priority], scheduled: [:priority], retryable: [:priority]]

  @doc """
  After an edit changed the item's caption, in the edit's transaction:
  bumps `analysis_generation` (I40) and, if the item is ready, queues a
  score. A video is queued only once it has been extracted; until then, the
  score its extraction queues will read the new caption.
  """
  def caption_changed(%Item{id: id} = item) do
    {1, _} = Repo.update_all(from(i in Item, where: i.id == ^id), inc: [analysis_generation: 1])

    if item.status == "ready" and
         (item.kind == "text_post" or
            Repo.exists?(from e in Extraction, where: e.content_id == ^id)) do
      enqueue_score(id)
    end

    :ok
  end

  ## Inputs

  @doc """
  What extracting a video needs: the provider's playback URL and the
  duration. `{:skip, reason}` if the item isn't a ready video.
  """
  def extract_inputs(content_id) do
    query =
      from i in Item,
        join: v in ShortVideo,
        on: v.content_id == i.id,
        where: i.id == ^content_id,
        select: {i.status, v}

    case Repo.one(query) do
      {"ready", %ShortVideo{playback_id: playback_id, duration_ms: duration_ms} = video}
      when is_binary(playback_id) and is_integer(duration_ms) and duration_ms > 0 ->
        url = Video.provider!(video.provider).playback_url(playback_id)
        {:ok, %{media_url: url, duration_ms: duration_ms}}

      {"ready", _video} ->
        {:skip, :no_media}

      {_status, _video} ->
        {:skip, :not_ready}

      nil ->
        {:skip, :not_a_video}
    end
  end

  @doc """
  What scoring needs, read with the item's `analysis_generation`:
  `{:ok, %{generation:, texts:, frames:}}`. A video is scored only after its
  extraction has run (successfully or not), since that queues its score.
  """
  def score_inputs(content_id) do
    query =
      from i in Item,
        left_join: t in TextPost,
        on: t.content_id == i.id,
        left_join: e in Extraction,
        on: e.content_id == i.id,
        where: i.id == ^content_id,
        select: %{
          status: i.status,
          kind: i.kind,
          generation: i.analysis_generation,
          caption: i.caption,
          body: t.body,
          extraction: e
        }

    case Repo.one(query) do
      nil ->
        {:skip, :gone}

      %{status: status} when status != "ready" ->
        {:skip, :not_ready}

      %{kind: "short_video", extraction: nil} ->
        {:skip, :not_extracted}

      row ->
        # A re-extraction committing between this read and the next is
        # followed by its own score job, which overwrites this one's result.
        {:ok,
         %{
           generation: row.generation,
           texts: %{caption: row.caption, body: row.body, transcript: transcript(row.extraction)},
           frames: frames(content_id, row.extraction)
         }}
    end
  end

  defp transcript(%Extraction{transcript: text}) when text not in [nil, ""], do: text
  defp transcript(_), do: nil

  defp frames(_content_id, nil), do: nil
  defp frames(_content_id, %Extraction{image_model: nil}), do: nil

  defp frames(content_id, %Extraction{image_model: model}) do
    embeddings =
      from(f in Frame, where: f.content_id == ^content_id, order_by: f.idx, select: f.embedding)
      |> Repo.all()
      |> Enum.map(&Pgvector.to_list/1)

    if embeddings == [], do: nil, else: %{model: model, embeddings: embeddings}
  end

  ## Storing

  @doc """
  Stores an extraction (the service's response) and queues the item's
  score, unless the item has been removed (I41). Replaces any earlier
  extraction. `opts`: `:priority` for the score job; `:after_check`, a test
  seam run while holding the lock.
  """
  def store_extraction(content_id, %{} = response, opts \\ []) do
    write(content_id, opts, fn _locked ->
      frames = response["frames"] || %{}
      transcript = response["transcript"]

      replace_extraction(content_id, %{
        extractor_version: response["extractor_version"],
        has_audio: response["has_audio"],
        transcript: transcript && transcript["text"],
        transcript_language: transcript && transcript["language"],
        transcriber_model: transcript && transcript["model"],
        image_model: frames["model"],
        timings_ms: response["timings_ms"],
        error: nil
      })

      rows =
        Enum.zip(frames["embeddings"] || [], frames["timestamps_ms"] || [])
        |> Enum.with_index()
        |> Enum.map(fn {{embedding, ts}, idx} ->
          %{
            content_id: content_id,
            idx: idx,
            timestamp_ms: ts,
            embedding: Pgvector.HalfVector.new(embedding)
          }
        end)

      Repo.insert_all(Frame, rows)
      enqueue_score(content_id, opts)
      :stored
    end)
  end

  @doc """
  Records that extracting a video failed for good (`code`, such as
  `media_decode_failed`), and queues its score: the caption alone still
  says something. `mix tspec.ml.backfill --retry-errors` tries again once
  the cause is fixed.
  """
  def store_extraction_error(content_id, code, opts \\ []) when is_binary(code) do
    write(content_id, opts, fn _locked ->
      replace_extraction(content_id, %{error: code})
      enqueue_score(content_id, opts)
      :stored
    end)
  end

  defp replace_extraction(content_id, fields) do
    Repo.delete_all(from f in Frame, where: f.content_id == ^content_id)

    Repo.insert!(
      struct(Extraction, [content_id: content_id, extracted_at: now()] ++ Map.to_list(fields)),
      on_conflict: :replace_all,
      conflict_target: :content_id
    )
  end

  @doc """
  Stores a score (the service's response) made from inputs at `generation`,
  if the item is still at it (I40) and hasn't been removed (I41). If the
  generation moved, nothing is stored and a fresh score is queued. Returns
  `{:ok, :stored | :stale | :removed}`. Never writes `content_topics`: the
  policy's labels are kept on the analysis, unused (shadow mode).
  """
  def store_analysis(content_id, generation, %{} = response, opts \\ []) do
    write(content_id, opts, fn
      %{generation: ^generation} ->
        Repo.insert!(
          %ContentAnalysis{
            content_id: content_id,
            generation: generation,
            contract: response["contract"],
            models: response["models"],
            prompts_version: response["prompts_version"],
            policy_version: response["policy_version"],
            raw_scores: response["raw_scores"],
            labels: response["labels"] || [],
            scored_at: now()
          },
          on_conflict: :replace_all,
          conflict_target: :content_id
        )

        Repo.delete_all(from e in Embedding, where: e.content_id == ^content_id)
        model = get_in(response, ["models", "text"])

        rows =
          for {kind, vector} <- response["text_embeddings"] || %{},
              kind in Embedding.kinds(),
              do: %{
                content_id: content_id,
                kind: kind,
                model: model,
                embedding: Pgvector.HalfVector.new(vector)
              }

        Repo.insert_all(Embedding, rows)
        :stored

      _moved ->
        enqueue_score(content_id, opts)
        :stale
    end)
  end

  # Runs `fun` with the item locked, if it's still ready; `{:ok, :removed}`
  # otherwise. The lock is `FOR NO KEY UPDATE`, like the item's other
  # writers: it doesn't block the `FOR KEY SHARE` that foreign-key checks
  # take (I20).
  defp write(content_id, opts, fun) do
    Repo.transact(fn ->
      locked =
        from(i in Item,
          where: i.id == ^content_id,
          lock: "FOR NO KEY UPDATE",
          select: %{status: i.status, generation: i.analysis_generation}
        )
        |> Repo.one()

      case locked do
        %{status: "ready"} ->
          if hook = Keyword.get(opts, :after_check), do: hook.()
          {:ok, fun.(locked)}

        _ ->
          {:ok, :removed}
      end
    end)
  end

  @doc "Deletes everything stored for an item. `remove_item` calls it in its transaction (I41)."
  def delete_for(content_id) do
    for schema <- [Frame, Embedding, Extraction, ContentAnalysis] do
      Repo.delete_all(from r in schema, where: r.content_id == ^content_id)
    end

    :ok
  end

  defp now, do: DateTime.utc_now(:second)
end
