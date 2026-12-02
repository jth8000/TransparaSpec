defmodule TSpec.Analysis.ScoreWorker do
  @moduledoc """
  Scores an item with the ML service, from its caption, body, transcript and
  stored frames, and stores the raw scores and text embeddings
  (`TSpec.Analysis`), unless its inputs changed meanwhile (I40) or it was
  removed (I41).

    * **Busy, or no answer about this item** (an outage, a wrong secret, a
      version skew): waits and tries again, without using up an attempt, for
      up to a day (`TSpec.Analysis.Waiting`, I44).
    * **`frame_model_mismatch`**: the stored frames came from another image
      model, so the video is extracted again, which queues a new score.
    * **A failure on this item** (`deadline_exceeded`, `internal`) is tried
      up to five times, 5, 10, 15 and 20 minutes apart. A job that gives up
      leaves the item for the nightly backfill (`TSpec.Analysis.BackfillWorker`).

  Uniqueness covers only jobs that haven't started (I42).
  """
  use Oban.Worker,
    queue: :ml,
    max_attempts: 5,
    unique: [
      keys: [:content_id],
      period: :infinity,
      states: [:available, :scheduled, :retryable, :suspended]
    ]

  alias TSpec.{Analysis, ML}
  alias TSpec.Analysis.Waiting

  # Longer than the wait for the service's answer (I43).
  @impl Oban.Worker
  def timeout(_job), do: ML.receive_timeout_ms(ML.score_deadline_ms()) + :timer.seconds(30)

  @impl Oban.Worker
  def backoff(job), do: Waiting.backoff(job)

  @impl Oban.Worker
  def perform(%Oban.Job{args: %{"content_id" => id}} = job) do
    opts = [priority: job.priority]

    with {:ok, inputs} <- Analysis.score_inputs(id) do
      case ML.score(id, inputs.texts, inputs.frames) do
        {:ok, response} ->
          {:ok, _} = Analysis.store_analysis(id, inputs.generation, response, opts)
          :ok

        {:error, :busy, seconds} ->
          Waiting.snooze(job, "busy", seconds)

        {:error, :unavailable, code} ->
          Waiting.snooze(job, code)

        {:error, :permanent, "frame_model_mismatch"} ->
          :ok = Analysis.enqueue_extract(id, opts)
          {:cancel, "frame_model_mismatch"}

        {:error, :permanent, code} ->
          {:cancel, code}

        {:error, :failed, code} ->
          {:error, code}
      end
    else
      {:skip, _reason} -> :ok
    end
  end
end
