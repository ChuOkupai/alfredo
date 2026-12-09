# Remote access for web chats (opt-in)

By default Alfredo only talks to apps on your machine: they start `alfredo mcp` as a child
process over stdio, and no port is opened.

Web chats (Claude.ai, Mistral Le Chat) run on the provider's servers and cannot start a local
process. To use Alfredo from them you must expose an HTTPS endpoint. This mode is **off unless
you start it**, and it is deliberately narrow. Read the risks first.

## Risks

- **The chat provider sees what the model retrieves and writes.** Every memory sent to the web
  chat is processed and possibly kept under the provider's own retention policy.
- **The server is reachable from the internet** through the tunnel, by anyone holding the
  bearer token. Treat the token like a password. Rotate it if it leaks.
- **Uptime equals exposure.** Stop the server and the tunnel when you are done.
- Local stdio access stays the default and the safest path. Prefer a desktop app
  (Claude Desktop, LM Studio) when you can.

## What a web chat can reach

The HTTP transport always runs with the **`remote` profile**:

- Only circles listed in `remote_circles` in `config.toml`. **None by default**: with an empty
  list, the web chat sees nothing.
- Only `public` and `private` memories. Anything that would need your approval is denied at
  once (nobody is at the machine to answer a dialog), with no cached approval and no override.
- Writes are limited to `memory_log_episode` and `memory_add_fact`, at `private` or below and
  inside `remote_circles`. Other write tools are not even listed.
- Each audit entry records the transport and the token id, for example
  `claude-ai [transport=http token=tok_1a2b3c4d5e]`.

Choose the circles once:

```toml
# ~/.alfredo/config.toml
remote_circles = ["pro", "hobbies"]
```

or with `uv run alfredo init --remote-circles pro,hobbies`.

## 1. Start the HTTP server with token auth

```sh
uv run alfredo mcp --transport http --auth token \
  --port 8765 --path /mcp --allowed-host '<your public host>' --agent-name claude-ai
```

- The bearer token is random, kept in the OS credential store (service `alfredo.remote`) and
  compared in constant time. It is created on first use.
- `alfredo token show` prints it and its id. `alfredo token rotate` replaces it: restart the
  server afterwards.
- Without `--auth token` the server binds to loopback only and refuses `--allowed-host`, so it
  cannot be tunneled.
- Host and Origin headers are checked on every request (DNS rebinding protection). Through a
  tunnel, pass the public host name with `--allowed-host` (repeatable, wildcards allowed, for
  example `'*.trycloudflare.com'`).
- `--profile` can only be `remote` over HTTP.

## 2. Open a tunnel

```sh
uv run alfredo tunnel --provider tailscale     # Tailscale Funnel, stable https://<machine>.<tailnet>.ts.net
uv run alfredo tunnel --provider cloudflared   # Cloudflare quick tunnel, new https://<random>.trycloudflare.com each run
uv run alfredo tunnel --provider tailscale --dry-run
```

`alfredo tunnel` installs nothing. It checks that the binary is on your `PATH`, that the local
server rejects calls without the token and accepts the public Host header, then starts the
tunnel and prints the URL and the header to paste. `--dry-run` runs the checks only.

- **Tailscale Funnel** needs MagicDNS, HTTPS certificates and the `funnel` attribute in your
  tailnet policy. It runs in the background: check it with `tailscale funnel status`, stop it
  with `tailscale funnel reset`.
- **Cloudflare quick tunnels** stay in the foreground until Ctrl+C and are meant for testing.

## 3. Add the connector

- **Claude.ai**: Settings > Connectors > Add custom connector. Paste the URL
  (`https://.../mcp`) and the `Authorization: Bearer <token>` header.
- **Le Chat**: add a custom MCP connector with the URL and a Bearer token.
- **ChatGPT**: custom connectors require OAuth, which Alfredo does not provide yet.

## 4. Stop

- Ctrl+C in the `alfredo mcp` terminal.
- `tailscale funnel reset`, or Ctrl+C for `cloudflared`.
- `alfredo token rotate` if you shared the token anywhere you no longer trust.
