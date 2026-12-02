defmodule Mix.Tasks.Tspec.Ml.Backfill do
  @shortdoc "Queues analysis jobs for ready items that need them (ADR 0016)"
  @moduledoc """
  Queues extraction and score jobs at backfill priority, behind new items
  and edits. The server's `ml` queue runs them, one at a time.

      mix tspec.ml.backfill                  never extracted, or not scored since the last edit
      mix tspec.ml.backfill --stale          made differently than the service would now
      mix tspec.ml.backfill --retry-errors   videos whose extraction failed for good
      mix tspec.ml.backfill --rescore-all
      mix tspec.ml.backfill --reextract-all

  `--stale` asks the service (`GET /health`) which models and prompts it
  uses now. Needs TSPEC_ML_URL (see AGENTS.md). Modes are in
  `TSpec.Analysis.Backfill`.
  """
  use Mix.Task

  alias TSpec.{Analysis, ML}
  alias TSpec.Analysis.Backfill

  @switches [
    stale: :boolean,
    retry_errors: :boolean,
    rescore_all: :boolean,
    reextract_all: :boolean
  ]

  @impl Mix.Task
  def run(args) do
    {opts, _} = OptionParser.parse!(args, strict: @switches)

    # This node only queues: the server's node runs the jobs. One started
    # here would be cut off when the task exits.
    oban = Application.fetch_env!(:tspec, Oban)
    Application.put_env(:tspec, Oban, Keyword.merge(oban, queues: false, plugins: false))
    Mix.Task.run("app.start")

    unless ML.enabled?(), do: Mix.raise("TSPEC_ML_URL isn't set, so nothing would run the jobs")

    %{extract: extract, score: score} = opts |> mode() |> Backfill.candidates()
    priority = Analysis.backfill_priority()
    Enum.each(extract, &Analysis.enqueue_extract(&1, priority: priority))
    Enum.each(score, &Analysis.enqueue_score(&1, priority: priority))
    Mix.shell().info("Queued #{length(extract)} extractions and #{length(score)} scores.")
  end

  defp mode(opts) do
    case Enum.filter(Keyword.keys(@switches), &opts[&1]) do
      [] -> :missing
      [:stale] -> {:stale, info!()}
      [:retry_errors] -> :errors
      [:rescore_all] -> :rescore_all
      [:reextract_all] -> :reextract_all
      _ -> Mix.raise("pick one of --stale, --retry-errors, --rescore-all, --reextract-all")
    end
  end

  defp info! do
    case ML.info() do
      {:ok, info} -> info
      {:error, :busy, _seconds} -> Mix.raise("the ML service is busy; try again")
      {:error, _kind, code} -> Mix.raise("the ML service didn't answer GET /health: #{code}")
    end
  end
end
