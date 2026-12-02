defmodule TSpec.MLTest do
  @moduledoc """
  The ML service client against Req.Test stubs that serve the service's own
  contract examples (`services/ml/contract/`), which its tests validate
  against its schemas. So a change to either side that breaks the other
  fails here or there.
  """
  use ExUnit.Case, async: true

  alias TSpec.ML

  @contract Path.expand("../../../../services/ml/contract", __DIR__)
  @id "0193a5b2-7c1e-7f00-8000-000000000001"

  defp contract(name), do: @contract |> Path.join(name) |> File.read!() |> Jason.decode!()

  defp serve(status, body, headers \\ []) do
    Req.Test.stub(ML, fn conn ->
      conn = Enum.reduce(headers, conn, fn {k, v}, c -> Plug.Conn.put_resp_header(c, k, v) end)
      conn |> Plug.Conn.put_status(status) |> Req.Test.json(body)
    end)
  end

  # Captures what the client sent, and answers with `response`.
  defp capture(response) do
    parent = self()

    Req.Test.stub(ML, fn conn ->
      {:ok, body, conn} = Plug.Conn.read_body(conn)
      send(parent, {:request, conn.method, conn.request_path, conn.req_headers, body})
      Req.Test.json(conn, response)
    end)
  end

  describe "the contract" do
    test "an extraction sends the fields the service's example request has" do
      capture(contract("extract_video.response.json"))
      url = "https://customer-abc.cloudflarestream.com/4f2c9d/manifest/video.m3u8"

      assert {:ok, %{"frames" => %{"embeddings" => [_ | _]}, "transcript" => %{"text" => _}}} =
               ML.extract_video(@id, url, 31_500)

      assert_received {:request, "POST", "/v1/extract/video", headers, body}
      assert {"authorization", "Bearer test-only-ml-secret-0123456789abcdef"} in headers
      sent = Jason.decode!(body)

      assert Map.keys(sent) |> Enum.sort() ==
               contract("extract_video.request.json") |> Map.keys() |> Enum.sort()

      assert sent["deadline_ms"] == 30_000 + 31_500
    end

    test "a score sends the fields the service's example request has" do
      capture(contract("score.response.json"))
      example = contract("score.request.json")
      frames = %{model: example["frames"]["model"], embeddings: example["frames"]["embeddings"]}

      texts = %{caption: example["caption"], body: nil, transcript: example["transcript"]}

      assert {:ok, %{"raw_scores" => %{}, "prompts_version" => _, "labels" => []}} =
               ML.score(@id, texts, frames)

      assert_received {:request, "POST", "/v1/score", _headers, body}
      sent = Jason.decode!(body)
      # `body` is sent as null; the example leaves it out.
      assert Map.keys(sent) -- ["body"] == Map.keys(example) |> Enum.sort()
      assert sent["deadline_ms"] == ML.score_deadline_ms()
    end

    test "health names the service's models and versions" do
      serve(200, contract("health.response.json"))

      assert {:ok, %{"models" => %{"image" => _, "text" => _, "transcriber" => _}}} = ML.info()
    end
  end

  describe "errors" do
    test "busy carries the service's Retry-After" do
      serve(503, contract("error.busy.json"), [{"retry-after", "7"}])
      assert {:error, :busy, 7} = ML.score(@id, %{caption: "hi"}, nil)
    end

    test "a 503 that isn't the service's busy is an outage (I44)" do
      serve(503, "<html>no healthy upstream</html>")
      assert {:error, :unavailable, "http_503"} = ML.score(@id, %{caption: "hi"}, nil)
    end

    test "only the service's verdict on the media is permanent" do
      serve(422, %{error: "media_decode_failed", detail: "ffmpeg: …"})

      assert {:error, :permanent, "media_decode_failed"} =
               ML.extract_video(@id, "https://a/b", 1000)

      serve(409, %{error: "frame_model_mismatch"})
      assert {:error, :permanent, "frame_model_mismatch"} = ML.score(@id, %{}, nil)
    end

    test "the service's failures on this input are attempts" do
      for {status, code} <- [
            {500, "media_tool_killed"},
            {500, "internal"},
            {502, "media_not_found"},
            {504, "deadline_exceeded"}
          ] do
        serve(status, %{error: code})
        assert {:error, :failed, ^code} = ML.extract_video(@id, "https://a/b", 1000)
      end
    end

    test "anything that isn't an answer about this input is an outage (I44)" do
      # The deployment's secret and allowlist, and a request it rejects as
      # malformed (a version skew), are never the item's fault.
      serve(401, %{error: "unauthorized"})
      assert {:error, :unavailable, "unauthorized"} = ML.score(@id, %{caption: "hi"}, nil)
      serve(400, contract("error.media_url_not_allowed.json"))

      assert {:error, :unavailable, "media_url_not_allowed"} =
               ML.extract_video(@id, "https://x.test/a.m3u8", 1000)

      serve(422, contract("error.invalid_request.json"))
      assert {:error, :unavailable, "invalid_request"} = ML.score(@id, %{caption: "hi"}, nil)

      # Nor is a media host that's down or refusing us.
      serve(502, %{error: "media_fetch_failed", detail: "HTTP 503"})

      assert {:error, :unavailable, "media_fetch_failed"} =
               ML.extract_video(@id, "https://a/b", 1000)

      # Something other than the service answered: its text isn't kept.
      serve(404, %{error: "Not Found"})
      assert {:error, :unavailable, "http_404"} = ML.score(@id, %{caption: "hi"}, nil)
      serve(502, "<html>bad gateway</html>")
      assert {:error, :unavailable, "http_502"} = ML.score(@id, %{caption: "hi"}, nil)
      Req.Test.stub(ML, &Plug.Conn.send_resp(&1, 200, "ok"))
      assert {:error, :unavailable, "invalid_response"} = ML.score(@id, %{caption: "hi"}, nil)

      Req.Test.stub(ML, &Req.Test.transport_error(&1, :econnrefused))

      assert {:error, :unavailable, "transport_econnrefused"} =
               ML.score(@id, %{caption: "hi"}, nil)

      # A TLS alert's reason is a tuple.
      alert = {:tls_alert, {:handshake_failure, ~c"received SERVER ALERT: Handshake Failure"}}
      Req.Test.stub(ML, &Req.Test.transport_error(&1, alert))
      assert {:error, :unavailable, "transport_error"} = ML.score(@id, %{caption: "hi"}, nil)
    end

    test "every error code the service lists is sorted" do
      # A code this client doesn't know is handled as an outage: safe, but a
      # new verdict on the media would then be retried for a day.
      for {code, _status} <- contract("errors.json") do
        assert ML.error_kind(code) in [:busy, :permanent, :failed, :unavailable], code
      end
    end
  end

  describe "limits" do
    test "the wait outlasts the deadline by one uninterruptible Whisper window (I43)" do
      for deadline <- [ML.score_deadline_ms(), ML.extract_deadline_ms(180_000)] do
        assert ML.receive_timeout_ms(deadline) >= deadline + 30_000
      end

      assert ML.extract_deadline_ms(600_000) == 300_000
      assert ML.max_receive_timeout_ms() == ML.receive_timeout_ms(300_000)
    end

    test "texts are cut to the service's limit in code points, not graphemes" do
      assert ML.cut(nil) == nil
      assert ML.cut("short") == "short"
      long = String.duplicate("a", ML.max_text_chars() + 5)
      assert String.length(ML.cut(long)) == ML.max_text_chars()
      # One grapheme, two code points: "e" and a combining acute accent.
      accented = String.duplicate("é", ML.max_text_chars())
      cut = ML.cut(accented)
      assert length(String.to_charlist(cut)) == ML.max_text_chars()
      assert String.length(cut) == div(ML.max_text_chars(), 2)
    end
  end
end
