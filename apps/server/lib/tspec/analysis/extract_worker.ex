defmodule TSpec.Analysis.ExtractWorker do
  @moduledoc """
  Sends a ready video to the ML service for extraction (transcript and frame
  embeddings), stores the result and queues the item's score
  (`TSpec.Analysis`).

    * **Busy, or no answer about this video** (an outage, the media host
      being down, a wrong secret or allowlist): waits and tries again,
      without using up an attempt or recording anything, for up to a day
      (`TSpec.Analysis.Waiting`, I44).
    * **A verdict on the media** (it can't be decoded, it has no video
      stream...): the code is stored and the job cancelled. The caption is
      still scored.
    * **A failure on this video** (`deadline_exceeded`, `media_tool_killed`,
      `media_not_found`, `internal`) is tried twice more, 5 and then 10
      minutes later. A failure caused by the file itself, such as running
      out of memory, repeats on every attempt, and each can take minutes of
      the service's time. After the last one, the code is stored as for a
      verdict.

  Uniqueness covers only jobs that haven't started (I42).
  """
  use Oban.Worker,
    queue: :ml,
    max_attempts: 3,
    unique: [
      keys: [:content_id],
      period: :infinity,
      states: [:available, :scheduled, :retryable, :suspended]
    ]

  alias TSpec.{Analysis, ML}
  alias TSpec.Analysis.Waiting

  # Longer than the longest wait for the service's answer (I43), and so
  # constant: oban_config_test calls it with an empty job.
  @impl Oban.Worker
  def timeout(_job), do: ML.max_receive_timeout_ms() + :timer.seconds(30)

  @impl Oban.Worker
  def backoff(job), do: Waiting.backoff(job)

  @impl Oban.Worker
  def perform(%Oban.Job{args: %{"content_id" => id}} = job) do
    opts = [priority: job.priority]

    with {:ok, %{media_url: url, duration_ms: duration_ms}} <- Analysis.extract_inputs(id) do
      case ML.extract_video(id, url, duration_ms) do
        {:ok, response} ->
          {:ok, _} = Analysis.store_extraction(id, response, opts)
          :ok

        {:error, :busy, seconds} ->
          Waiting.snooze(job, "busy", seconds)

        {:error, :unavailable, code} ->
          Waiting.snooze(job, code)

        {:error, :permanent, code} ->
          {:ok, _} = Analysis.store_extraction_error(id, code, opts)
          {:cancel, code}

        {:error, :failed, code} when job.attempt >= job.max_attempts ->
          {:ok, _} = Analysis.store_extraction_error(id, code, opts)
          {:cancel, code}

        {:error, :failed, code} ->
          {:error, code}
      end
    else
      {:skip, _reason} -> :ok
    end
  end
end
