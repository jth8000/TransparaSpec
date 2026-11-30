import Config

# config/runtime.exs is executed for all environments, including
# during releases. It is executed after compilation and before the
# system starts, so it is typically used to load production configuration
# and secrets from environment variables or elsewhere. Do not define
# any compile-time configuration in here, as it won't be applied.
# The block below contains prod specific runtime configuration.

# ## Using releases
#
# If you use `mix release`, you need to explicitly enable the server
# by passing the PHX_SERVER=true when you start it:
#
#     PHX_SERVER=true bin/tspec start
#
# Alternatively, you can use `mix phx.gen.release` to generate a `bin/server`
# script that automatically sets the env var above.
if System.get_env("PHX_SERVER") do
  config :tspec, TSpecWeb.Endpoint, server: true
end

config :tspec, TSpecWeb.Endpoint, http: [port: String.to_integer(System.get_env("PORT", "4000"))]

if config_env() == :dev do
  # Reload browser tabs when matching files change.
  config :tspec, TSpecWeb.Endpoint,
    live_reload: [
      web_console_logger: true,
      patterns: [
        # Static assets, except user uploads
        ~r"priv/static/(?!uploads/).*\.(js|css|png|jpeg|jpg|gif|svg)$"E,
        # Gettext translations
        ~r"priv/gettext/.*\.po$"E,
        # Router, Controllers, LiveViews and LiveComponents
        ~r"lib/tspec_web/router\.ex$"E,
        ~r"lib/tspec_web/(controllers|live|components)/.*\.(ex|heex)$"E
      ]
    ]
end

# Video provider for new uploads (ADR 0005). Dev/test default to the local
# ffmpeg emulator; production defaults to Cloudflare Stream. Set
# VIDEO_PROVIDER=cloudflare plus the CF_* variables to try Cloudflare in dev.
if provider = System.get_env("VIDEO_PROVIDER") do
  config :tspec, :video_provider, provider
end

if config_env() == :prod do
  config :tspec, :video_provider, System.get_env("VIDEO_PROVIDER", "cloudflare")
end

if config_env() != :test and System.get_env("CF_ACCOUNT_ID") do
  config :tspec, TSpec.Video.CloudflareStream,
    account_id: System.fetch_env!("CF_ACCOUNT_ID"),
    api_token: System.fetch_env!("CF_STREAM_TOKEN"),
    webhook_secret: System.fetch_env!("CF_WEBHOOK_SECRET"),
    customer_subdomain: System.fetch_env!("CF_CUSTOMER_SUBDOMAIN")
end

# The ML service (TSpec.ML, ADR 0003). Unset, nothing is analyzed.
if config_env() != :test and System.get_env("TSPEC_ML_URL") do
  config :tspec, TSpec.ML, url: System.fetch_env!("TSPEC_ML_URL")

  if config_env() == :prod do
    config :tspec, TSpec.ML,
      secret:
        System.get_env("TSPEC_ML_SECRET") ||
          raise("environment variable TSPEC_ML_SECRET is missing")
  end
end

if config_env() == :prod do
  config :tspec,
    login_code_secret:
      System.get_env("LOGIN_CODE_SECRET") ||
        raise("environment variable LOGIN_CODE_SECRET is missing"),
    client_url:
      System.get_env("CLIENT_URL") || raise("environment variable CLIENT_URL is missing")

  # The deployed web client may call the API from the browser (CORS). An
  # origin is scheme://host[:port], so drop any path from CLIENT_URL.
  client_uri = URI.parse(System.fetch_env!("CLIENT_URL"))

  client_origin =
    %URI{scheme: client_uri.scheme, host: client_uri.host, port: client_uri.port}
    |> URI.to_string()

  config :tspec, :cors_origins, [client_origin]

  # Fly's proxy sets Fly-Client-IP on every request (overwriting any value a
  # client sent), and the app is only reachable through it. Rate limits key
  # on this address. Set CLIENT_IP_HEADER to "" when not behind such a proxy.
  config :tspec,
         :client_ip_header,
         (case System.get_env("CLIENT_IP_HEADER", "fly-client-ip") do
            "" -> nil
            header -> String.downcase(header)
          end)

  database_url =
    System.get_env("DATABASE_URL") ||
      raise """
      environment variable DATABASE_URL is missing.
      For example: ecto://USER:PASS@HOST/DATABASE
      """

  maybe_ipv6 = if System.get_env("ECTO_IPV6") in ~w(true 1), do: [:inet6], else: []

  # TLS to Postgres, verifying the server's certificate (against the OS CA
  # store, so the release image needs ca-certificates) and hostname. Set
  # DATABASE_SSL=false only for a database reached solely over a private
  # network that doesn't offer TLS.
  database_ssl = System.get_env("DATABASE_SSL", "true") not in ~w(false 0)

  config :tspec, TSpec.Repo,
    ssl: database_ssl,
    url: database_url,
    pool_size: String.to_integer(System.get_env("POOL_SIZE") || "10"),
    # For machines with several cores, consider starting multiple pools of `pool_size`
    # pool_count: 4,
    socket_options: maybe_ipv6

  # The secret key base is used to sign/encrypt cookies and other secrets.
  # A default value is used in config/dev.exs and config/test.exs but you
  # want to use a different value for prod and you most likely don't want
  # to check this value into version control, so we use an environment
  # variable instead.
  secret_key_base =
    System.get_env("SECRET_KEY_BASE") ||
      raise """
      environment variable SECRET_KEY_BASE is missing.
      You can generate one by calling: mix phx.gen.secret
      """

  host = System.get_env("PHX_HOST") || "example.com"

  config :tspec, :dns_cluster_query, System.get_env("DNS_CLUSTER_QUERY")

  # Feed sessions have one owner per cluster via :global (ADR 0011), which
  # only spans nodes that are actually connected. The private beta runs one
  # machine (ADR 0013); a second, unclustered machine would let two nodes
  # own the same feed session.
  unless System.get_env("DNS_CLUSTER_QUERY") do
    IO.puts(
      :stderr,
      "note: DNS_CLUSTER_QUERY is not set, so this node runs alone. That's the " <>
        "single-machine private beta (ADR 0013). Never run a second machine (Fly: " <>
        "--ha=false), or a blue-green or canary deploy, without clustering first."
    )
  end

  config :tspec, TSpecWeb.Endpoint,
    url: [host: host, port: 443, scheme: "https"],
    # WebSocket Origin check. Phoenix's default allows only `host`, but the
    # web client is served from CLIENT_URL, which may be another host.
    # Native apps send an Origin derived from the API URL, so `host` stays.
    # A connection with no Origin header (some native clients) is allowed.
    check_origin: ["https://" <> host, client_origin],
    http: [
      # Enable IPv6 and bind on all interfaces.
      # Set it to  {0, 0, 0, 0, 0, 0, 0, 1} for local network only access.
      # See the documentation on https://bandit.hexdocs.pm/Bandit.html#t:options/0
      # for details about using IPv6 vs IPv4 and loopback vs public addresses.
      ip: {0, 0, 0, 0, 0, 0, 0, 0}
    ],
    secret_key_base: secret_key_base

  # ## SSL Support
  #
  # To get SSL working, you will need to add the `https` key
  # to your endpoint configuration:
  #
  #     config :tspec, TSpecWeb.Endpoint,
  #       https: [
  #         ...,
  #         port: 443,
  #         cipher_suite: :strong,
  #         keyfile: System.get_env("SOME_APP_SSL_KEY_PATH"),
  #         certfile: System.get_env("SOME_APP_SSL_CERT_PATH")
  #       ]
  #
  # The `cipher_suite` is set to `:strong` to support only the
  # latest and more secure SSL ciphers. This means old browsers
  # and clients may not be supported. You can set it to
  # `:compatible` for wider support.
  #
  # `:keyfile` and `:certfile` expect an absolute path to the key
  # and cert in disk or a relative path inside priv, for example
  # "priv/ssl/server.key". For all supported SSL configuration
  # options, see https://plug.hexdocs.pm/Plug.SSL.html#configure/1
  #
  # We also recommend setting `force_ssl` in your config/prod.exs,
  # ensuring no data is ever sent via http, always redirecting to https:
  #
  #     config :tspec, TSpecWeb.Endpoint,
  #       force_ssl: [hsts: true]
  #
  # Check `Plug.SSL` for all available options in `force_ssl`.

  # ## Configuring the mailer
  #
  # In production you need to configure the mailer to use a different adapter.
  # Here is an example configuration for Mailgun:
  #
  #     config :tspec, TSpec.Mailer,
  #       adapter: Swoosh.Adapters.Mailgun,
  #       api_key: System.get_env("MAILGUN_API_KEY"),
  #       domain: System.get_env("MAILGUN_DOMAIN")
  #
  # Most non-SMTP adapters require an API client. Swoosh supports Req, Hackney,
  # and Finch out-of-the-box. This configuration is typically done at
  # compile-time in your config/prod.exs:
  #
  #     config :swoosh, :api_client, Swoosh.ApiClient.Req
  #
  # See https://swoosh.hexdocs.pm/Swoosh.html#module-installation for details.
end
