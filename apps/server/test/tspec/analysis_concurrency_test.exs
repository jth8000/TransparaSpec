defmodule TSpec.AnalysisConcurrencyTest do
  @moduledoc """
  Analysis guarantees that only show up with real concurrent transactions:
  the SQL sandbox runs a test on one connection, where locks never block.
  These run unboxed, so each process has its own connection and its writes
  commit; everything created is deleted afterwards. Not async, so committed
  rows never leak into tests that count things.
  """
  use TSpec.DataCase, async: false

  import TSpec.AccountsFixtures
  import TSpec.ContentFixtures

  alias Ecto.Adapters.SQL.Sandbox
  alias TSpec.{Accounts, Analysis, Content, Repo}
  alias TSpec.Analysis.ContentAnalysis

  @contract Path.expand("../../../../services/ml/contract", __DIR__)

  setup do
    ctx =
      unboxed(fn ->
        creator = user_fixture()
        %{creator: creator, post: text_post_fixture(creator)}
      end)

    on_exit(fn ->
      unboxed(fn ->
        Repo.delete_all(
          from j in Oban.Job, where: fragment("?->>'content_id'", j.args) == ^ctx.post.id
        )

        Repo.delete_all(from u in Accounts.User, where: u.id == ^ctx.creator.id)
      end)
    end)

    ctx
  end

  defp unboxed(fun), do: Sandbox.unboxed_run(Repo, fun)
  defp spawn_unboxed(fun), do: Task.async(fn -> unboxed(fun) end)
  defp blocked?(task), do: Task.yield(task, 200) == nil

  test "a removal waits for a score being stored, then deletes it (I41)", %{
    creator: creator,
    post: post
  } do
    response = @contract |> Path.join("score.response.json") |> File.read!() |> Jason.decode!()
    parent = self()

    # The job has checked that the item is ready, and holds its lock.
    job =
      spawn_unboxed(fn ->
        Analysis.store_analysis(post.id, 0, response,
          after_check: fn ->
            send(parent, :checked)
            receive do: (:write -> :ok)
          end
        )
      end)

    assert_receive :checked, 5_000

    # Without the lock, the removal would commit now, and the job would then
    # store an analysis of a removed item.
    removal =
      spawn_unboxed(fn -> Content.remove_item(Accounts.scope_for_user(creator), post.id) end)

    assert blocked?(removal)

    send(job.pid, :write)
    assert {:ok, :stored} = Task.await(job)
    assert :ok = Task.await(removal)

    assert unboxed(fn -> Repo.get(ContentAnalysis, post.id) end) == nil
  end
end
