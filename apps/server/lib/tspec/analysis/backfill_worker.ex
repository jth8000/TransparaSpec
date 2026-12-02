defmodule TSpec.Analysis.BackfillWorker do
  @moduledoc """
  Nightly: queues analysis for ready items that have none, or none since
  their last caption edit (`TSpec.Analysis.Backfill`, `:missing`), at
  backfill priority. That picks up items whose jobs gave up, after an outage
  of more than a day (I44) or a score's last failed attempt, without anyone
  running `mix tspec.ml.backfill`.

  A video whose extraction failed for good isn't retried here: its error is
  stored, and only `mix tspec.ml.backfill --retry-errors` tries it again,
  once the cause is fixed. Does nothing when ML is off.
  """
  use Oban.Worker, queue: :maintenance, max_attempts: 3

  alias TSpec.Analysis.Backfill
  alias TSpec.ML

  require Logger

  @impl Oban.Worker
  def perform(_job) do
    if ML.enabled?() do
      %{extract: extract, score: score} = Backfill.queue(:missing)
      Logger.info("ML backfill: queued #{extract} extractions and #{score} scores")
    end

    :ok
  end
end
