defmodule TSpec.ML do
  @moduledoc """
  The client for the ML service (`services/ml`, ADR 0003), called only from
  Oban jobs (`TSpec.Analysis`). Its contract is `services/ml/tspec_ml/schemas.py`;
  the examples in `services/ml/contract/` are what this client's tests
  decode, so a change on either side that breaks the other fails a test.

  Every work request carries a deadline, and Phoenix waits 30 s longer than
  that for the answer. The service checks its deadline between stages, but
  one Whisper window (about 30 s of audio) can't be interrupted, so it can
  overrun by that much. So the service gives up first and says why
  (`deadline_exceeded`), and Phoenix never abandons a request the service
  is still working on (docs/review/concurrency.md, I43).

  Results, sorted by the service's own error code
  (`services/ml/contract/errors.json`), never by status alone:

    * `{:ok, body}`
    * `{:error, :busy, seconds}`: it's working on another request
    * `{:error, :permanent, code}`: its verdict on this item's media (it
      can't be decoded, it has no video stream...), or frames from another
      image model. A retry won't change it.
    * `{:error, :failed, code}`: it tried this input and failed (it ran out
      of time, ffmpeg was killed, the media host said the file isn't
      there). Another attempt may work.
    * `{:error, :unavailable, code}`: no answer about this input at all: the
      network, a proxy, the media host being down, a wrong secret or
      media-host allowlist, a request it rejects as malformed (a version
      skew), or a code this client doesn't know. Jobs wait these out
      without using up attempts (I44).

  Codes are the service's `error` field, never its `detail`, which Oban
  keeps with the job; a video's permanent one is also stored with it.

  Config (`config :tspec, TSpec.ML`): `:url` (unset means ML is off: nothing
  is queued), `:secret`, and optional `:req_options` (tests plug in
  `Req.Test`).
  """

  @grace_ms 30_000
  @score_deadline_ms 30_000
  # The service's own deadline for a video: 30 s plus 1 s per second of
  # media, capped at 300 s (`tspec_ml/limits.py`). Sent explicitly, so both
  # sides work from one number.
  @extract_base_ms 30_000
  @extract_cap_ms 300_000
  # The service cuts each text to this many code points before embedding it
  # (`max_text_chars`); cutting here too keeps requests small.
  @max_text_chars 20_000
  # The service's verdict on this item's media: a retry won't change it.
  @about_the_media ~w(
    unsupported_media media_too_large media_decode_failed media_tool_crashed no_video
    frame_model_mismatch
  )
  # It tried this input and failed; another attempt may work. A media host
  # that says the file isn't there may be a CDN that hasn't caught up yet.
  @failed ~w(media_tool_killed media_not_found deadline_exceeded internal)
  # About this deployment or the media host, never the item: the secret, the
  # media-host allowlist, a request this Phoenix built wrong, a proxy's body
  # limit, a media host that's down or refusing us.
  @not_about_the_item ~w(
    unauthorized media_url_not_allowed invalid_request request_too_large media_fetch_failed
  )

  @doc "Whether a service is configured. If not, no analysis is queued."
  def enabled?, do: config()[:url] not in [nil, ""]

  def extract_deadline_ms(duration_ms) when is_integer(duration_ms) and duration_ms > 0,
    do: min(@extract_cap_ms, @extract_base_ms + duration_ms)

  def score_deadline_ms, do: @score_deadline_ms

  @doc "How long to wait for an answer to a request with this deadline."
  def receive_timeout_ms(deadline_ms), do: deadline_ms + @grace_ms

  @doc "The longest any request may wait (an extraction at the cap)."
  def max_receive_timeout_ms, do: receive_timeout_ms(@extract_cap_ms)

  def max_text_chars, do: @max_text_chars

  @doc "Transcript and frame embeddings for a video, fetched by the service from `media_url`."
  def extract_video(content_id, media_url, duration_ms) do
    deadline = extract_deadline_ms(duration_ms)

    post("/v1/extract/video", deadline, %{
      content_id: content_id,
      media_url: media_url,
      duration_ms: duration_ms,
      deadline_ms: deadline
    })
  end

  @doc """
  Raw per-topic scores and text embeddings. `texts` has `:caption`, `:body`
  and `:transcript` (each a string or nil); `frames` is
  `%{model: id, embeddings: [[float]]}` or nil.
  """
  def score(content_id, texts, frames) do
    body =
      %{
        content_id: content_id,
        caption: cut(texts[:caption]),
        body: cut(texts[:body]),
        transcript: cut(texts[:transcript]),
        deadline_ms: @score_deadline_ms
      }

    body = if frames, do: Map.put(body, :frames, frames), else: body
    post("/v1/score", @score_deadline_ms, body)
  end

  @doc "The model ids and versions the service would use now (`GET /health`)."
  def info do
    req()
    |> Req.get(url: "/health", receive_timeout: 10_000)
    |> result()
  end

  @doc false
  # Code points, as the service counts them: a grapheme can hold many.
  def cut(nil), do: nil
  def cut(text) when byte_size(text) <= @max_text_chars, do: text

  def cut(text) do
    case String.to_charlist(text) do
      chars when length(chars) > @max_text_chars ->
        chars |> Enum.take(@max_text_chars) |> List.to_string()

      _ ->
        text
    end
  end

  defp post(path, deadline_ms, body) do
    req()
    |> Req.post(url: path, json: body, receive_timeout: receive_timeout_ms(deadline_ms))
    |> result()
  end

  @doc """
  How the service's error `code` is handled: `:busy`, `:permanent`,
  `:failed` or `:unavailable`, or nil for a code it doesn't send (handled
  as `:unavailable`).
  """
  def error_kind("busy"), do: :busy
  def error_kind(code) when code in @about_the_media, do: :permanent
  def error_kind(code) when code in @failed, do: :failed
  def error_kind(code) when code in @not_about_the_item, do: :unavailable
  def error_kind(_code), do: nil

  defp result({:ok, %Req.Response{status: 200, body: body}}) when is_map(body), do: {:ok, body}
  defp result({:ok, %Req.Response{status: 200}}), do: {:error, :unavailable, "invalid_response"}

  defp result({:ok, %Req.Response{status: status, body: body} = response}) do
    code = with %{"error" => code} when is_binary(code) <- body, do: code, else: (_ -> nil)

    case error_kind(code) do
      :busy -> {:error, :busy, retry_after(response)}
      nil -> {:error, :unavailable, "http_#{status}"}
      kind -> {:error, kind, code}
    end
  end

  # A TLS alert's reason is a tuple, which can't be part of a string.
  defp result({:error, %Req.TransportError{reason: reason}}) when is_atom(reason),
    do: {:error, :unavailable, "transport_#{reason}"}

  defp result({:error, _exception}), do: {:error, :unavailable, "transport_error"}

  defp retry_after(response) do
    with [value | _] <- Req.Response.get_header(response, "retry-after"),
         {seconds, ""} <- Integer.parse(value) do
      seconds |> max(1) |> min(300)
    else
      _ -> 5
    end
  end

  defp req do
    Req.new(
      [base_url: config!(:url), auth: {:bearer, config!(:secret)}, retry: false] ++
        Keyword.get(config(), :req_options, [])
    )
  end

  defp config, do: Application.get_env(:tspec, __MODULE__, [])

  defp config!(key) do
    case Keyword.fetch(config(), key) do
      {:ok, value} when value not in [nil, ""] -> value
      _ -> raise ArgumentError, "missing config :tspec, #{inspect(__MODULE__)}, #{inspect(key)}"
    end
  end
end
