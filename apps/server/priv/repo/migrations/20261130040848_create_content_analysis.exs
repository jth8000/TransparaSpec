defmodule TSpec.Repo.Migrations.CreateContentAnalysis do
  @moduledoc """
  What the ML service makes of each item (ADR 0016). Shadow mode: nothing
  here reaches `content_topics`.

    * `content_extractions`: how extracting a video went, and its transcript.
    * `content_frames`: its frame embeddings, at float16 (`halfvec`), so the
      item can be re-scored without fetching the video again. No dimension is
      fixed, so a model of another size needs no migration; a similarity
      index waits for a feature that uses one.
    * `content_analyses`: the latest raw per-topic scores, with the versions
      that made them.
    * `content_embeddings`: the text embeddings (caption, body, transcript).

  `content_items.analysis_generation` goes up when a score input changes (a
  caption edit). A score is stored only if it hasn't moved since the job
  read its inputs (docs/review/concurrency.md, I40).
  """
  use Ecto.Migration

  def change do
    alter table(:content_items) do
      add :analysis_generation, :integer, null: false, default: 0
    end

    create table(:content_extractions, primary_key: false) do
      add :content_id, references(:content_items, type: :binary_id, on_delete: :delete_all),
        primary_key: true

      add :extractor_version, :string
      add :has_audio, :boolean
      # Null when the video has no audio; "" when it has audio but no speech.
      add :transcript, :text
      add :transcript_language, :string
      add :transcriber_model, :string
      add :image_model, :string
      add :timings_ms, :map
      # A permanent error code (`media_decode_failed`, ...); null on success.
      add :error, :string
      add :extracted_at, :utc_datetime, null: false
    end

    create index(:content_extractions, [:error], where: "error IS NOT NULL")

    create table(:content_frames, primary_key: false) do
      add :content_id, references(:content_items, type: :binary_id, on_delete: :delete_all),
        primary_key: true

      add :idx, :smallint, primary_key: true
      add :timestamp_ms, :integer, null: false
      add :embedding, :halfvec, null: false
    end

    create table(:content_analyses, primary_key: false) do
      add :content_id, references(:content_items, type: :binary_id, on_delete: :delete_all),
        primary_key: true

      add :generation, :integer, null: false
      add :contract, :string, null: false
      add :models, :map, null: false
      add :prompts_version, :string, null: false
      add :policy_version, :string, null: false
      # modality → topic slug → raw score (not a probability).
      add :raw_scores, :map, null: false
      # The label policy's output, stored only: `[]` while no topic is enabled.
      add :labels, {:array, :map}, null: false
      add :scored_at, :utc_datetime, null: false
    end

    create table(:content_embeddings, primary_key: false) do
      add :content_id, references(:content_items, type: :binary_id, on_delete: :delete_all),
        primary_key: true

      add :kind, :string, primary_key: true
      add :model, :string, null: false
      add :embedding, :halfvec, null: false
    end

    create constraint(:content_embeddings, :valid_kind,
             check: "kind IN ('caption', 'body', 'transcript')"
           )
  end
end
