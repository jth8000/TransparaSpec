defmodule TSpec.Analysis.Extraction do
  @moduledoc """
  How extracting a video went: its transcript, the models that made it and
  its frames, or the permanent error that stopped it. One row per video.
  """
  use Ecto.Schema

  @primary_key {:content_id, :binary_id, autogenerate: false}
  schema "content_extractions" do
    field :extractor_version, :string
    field :has_audio, :boolean
    field :transcript, :string
    field :transcript_language, :string
    field :transcriber_model, :string
    field :image_model, :string
    field :timings_ms, :map
    field :error, :string
    field :extracted_at, :utc_datetime
  end
end
