defmodule TSpec.Analysis.Frame do
  @moduledoc "One frame's image embedding (float16), from the extraction's `image_model`."
  use Ecto.Schema

  @primary_key false
  schema "content_frames" do
    field :content_id, :binary_id, primary_key: true
    field :idx, :integer, primary_key: true
    field :timestamp_ms, :integer
    field :embedding, Pgvector.Ecto.HalfVector
  end
end
