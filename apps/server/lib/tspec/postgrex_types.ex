# Postgres types beyond Ecto's defaults: pgvector's `vector`, `halfvec` and
# `sparsevec`, for the embeddings in `content_frames` and
# `content_embeddings`. The Repo uses it (`types:` in config.exs).
Postgrex.Types.define(
  TSpec.PostgrexTypes,
  Pgvector.extensions() ++ Ecto.Adapters.Postgres.extensions(),
  []
)
