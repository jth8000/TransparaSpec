defmodule TSpec.Analysis.ContentAnalysis do
  @moduledoc """
  An item's latest raw per-topic scores (`modality → slug → score`), with
  the versions that made them and the `generation` of the inputs they were
  made from. `labels` is the label policy's output, stored only: in shadow
  mode it's always empty, and nothing here is written to `content_topics`.
  """
  use Ecto.Schema

  @primary_key {:content_id, :binary_id, autogenerate: false}
  schema "content_analyses" do
    field :generation, :integer
    field :contract, :string
    field :models, :map
    field :prompts_version, :string
    field :policy_version, :string
    field :raw_scores, :map
    field :labels, {:array, :map}
    field :scored_at, :utc_datetime
  end
end
