defmodule TSpec.Analysis.Embedding do
  @moduledoc "An item's text embedding (`caption`, `body` or `transcript`), float16."
  use Ecto.Schema

  @kinds ~w(caption body transcript)

  @primary_key false
  schema "content_embeddings" do
    field :content_id, :binary_id, primary_key: true
    field :kind, :string, primary_key: true
    field :model, :string
    field :embedding, Pgvector.Ecto.HalfVector
  end

  def kinds, do: @kinds
end
