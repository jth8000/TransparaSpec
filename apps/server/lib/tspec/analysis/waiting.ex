defmodule TSpec.Analysis.Waiting do
  @moduledoc """
  How ML jobs wait (I44). Only the service's own answer about an item counts
  against it (`TSpec.ML`):

    * **Busy, or no answer about the item** (an outage, the media host
      being down, a wrong secret or allowlist, a version skew): the job
      snoozes, which Oban doesn't count
      as an attempt, and records nothing about the item. The wait starts at
      the service's `Retry-After` or 5 s and roughly doubles, up to 15
      minutes: it's as long as the job has already waited. After a day of
      waiting the job gives up, still recording nothing, and the nightly
      backfill (`TSpec.Analysis.BackfillWorker`) queues the item again.
    * **A failure on this input** (`deadline_exceeded`, `media_tool_killed`,
      `media_not_found`, `internal`): an attempt. The next one waits 5
      minutes, then 10, then 15..., so a CDN that hasn't caught up yet
      doesn't use them all up.

  When the job started waiting is kept in its `meta` (`waiting_since`), which
  Oban's snooze and error leave alone, with the attempt it belongs to
  (`waiting_attempt`). An attempt ends only when the service answers about
  the item (or the job crashes), so the day is counted from that answer: a
  job that waited most of a day, then got one, doesn't give up early in the
  next outage.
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

  # Oban's snooze gives the attempt back, so `attempt` is the same on every
  # wake until the job errors.
  defp since(%Oban.Job{attempt: attempt, meta: meta}) do
    with ^attempt <- meta["waiting_attempt"],
         iso when is_binary(iso) <- meta["waiting_since"],
         {:ok, since, _offset} <- DateTime.from_iso8601(iso) do
      since
    else
      _ -> nil
    end
  end

  # Jobs run by `perform_job` in tests aren't in the table.
  defp mark(%Oban.Job{id: nil}, now), do: now

  defp mark(%Oban.Job{id: id, attempt: attempt}, now) do
    Repo.update_all(
      from(j in Oban.Job,
        where: j.id == ^id,
        update: [
          set: [
            meta:
              fragment(
                "? || jsonb_build_object('waiting_since', ?::text, 'waiting_attempt', ?::int)",
                j.meta,
                ^DateTime.to_iso8601(now),
                ^attempt
              )
          ]
        ]
      ),
      []
    )

    now
  end
end
