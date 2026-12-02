defmodule TSpec.Analysis.Waiting do
  @moduledoc """
  How ML jobs wait (I44). Only the service's own answer about an item counts
  against it (`TSpec.ML`):

    * **Busy, or no answer about the item** (an outage, a wrong secret or
      allowlist, a version skew): the job snoozes, which Oban doesn't count
      as an attempt, and records nothing about the item. The wait starts at
      the service's `Retry-After` or 5 s and roughly doubles, up to 15
      minutes: it's as long as the job has already waited. After a day of
      waiting the job gives up, still recording nothing, and `mix
      tspec.ml.backfill` finds the item.
    * **A failure on this input** (`deadline_exceeded`, `media_tool_killed`,
      `media_fetch_failed`, `internal`): an attempt. The next one waits 5
      minutes, then 10, then 15..., so a short blip at the media host doesn't
      use them all up.

  When the job started waiting is kept in its `meta` (`waiting_since`), which
  Oban's snooze leaves alone.
  """
  import Ecto.Query, only: [from: 2]

  alias TSpec.Repo

  @shortest_s 5
  @longest_s 15 * 60
  @give_up_after_s 24 * 60 * 60
  @attempt_backoff_s 5 * 60

  @doc "The worker's `backoff/1`: seconds before the next attempt after a failure."
  def backoff(%Oban.Job{attempt: attempt}), do: @attempt_backoff_s * attempt

  @doc """
  `{:snooze, seconds}`, or `{:cancel, reason}` once the job has waited a day.
  `at_least` is the service's `Retry-After`, if it sent one.
  """
  def snooze(%Oban.Job{} = job, code, at_least \\ 0) do
    now = DateTime.utc_now()
    waited = DateTime.diff(now, since(job) || mark(job, now))

    if waited >= @give_up_after_s,
      do: {:cancel, "gave_up_waiting: #{code}"},
      else: {:snooze, wait_s(waited, at_least)}
  end

  @doc false
  def wait_s(waited_s, at_least_s),
    do: waited_s |> max(@shortest_s) |> max(at_least_s) |> min(@longest_s)

  defp since(%Oban.Job{meta: %{"waiting_since" => iso}}) do
    case DateTime.from_iso8601(iso) do
      {:ok, since, _offset} -> since
      _ -> nil
    end
  end

  defp since(_job), do: nil

  # Jobs run by `perform_job` in tests aren't in the table.
  defp mark(%Oban.Job{id: nil}, now), do: now

  defp mark(%Oban.Job{id: id}, now) do
    Repo.update_all(
      from(j in Oban.Job,
        where: j.id == ^id,
        update: [
          set: [
            meta:
              fragment(
                "jsonb_set(?, '{waiting_since}', to_jsonb(?::text))",
                j.meta,
                ^DateTime.to_iso8601(now)
              )
          ]
        ]
      ),
      []
    )

    now
  end
end
