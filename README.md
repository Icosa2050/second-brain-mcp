# second-brain-mcp

Standalone MCP server that bridges Codex (or any MCP client) to a second-brain HTTP gateway.

## Tools
- `remember(content, tags=[], force=false)`
- `recall(query, limit=10)`
- `recent(limit=20)`
- `forget(id)`
- `remember_for_project(project, content, tags=[], force=false)`
- `recall_for_project(project, query, limit=10, scan_limit=60)`
- `recent_for_project(project, limit=20, scan_limit=120)`
- `list_projects(scan_limit=300)`

Project notes use tag namespace `project:<name>` (for example `project:kostula`).

## Environment
- `SECOND_BRAIN_URL` (default: `http://localhost:8088`)
- `SECOND_BRAIN_TIMEOUT_SECONDS` (default: `20`)
- `SECOND_BRAIN_DEFAULT_PROJECT` (optional; auto-adds `project:<name>` tag in `remember`)
- `SECOND_BRAIN_TOKEN` (optional; sent as `Authorization: Bearer <token>` on every gateway request; compatible when unset)
- `SECOND_BRAIN_API_KEY` (optional; sent as header for gateway auth)
- `SECOND_BRAIN_API_KEY_HEADER` (default: `X-Second-Brain-Key`)

## Local run
```bash
python -m venv .venv
.venv/bin/pip install -e .
SECOND_BRAIN_URL=http://localhost:8088 .venv/bin/second-brain-mcp
```

The process uses stdio transport (for MCP clients).

## Shared HTTP server
`second-brain-mcp-http` serves the same tools to many clients from one process
(stateless Streamable HTTP at `/mcp`, liveness at `/health`), instead of one
stdio process per agent. It uses the same environment, plus:
- `SECOND_BRAIN_MCP_HOST` (default `127.0.0.1`) and `SECOND_BRAIN_MCP_PORT` (default `8089`)
- `SECOND_BRAIN_MCP_ALLOWED_HOSTS` (optional, comma-separated extra `Host` values, with port)

**Clients are not authenticated.** Anyone who can reach the address can read and
change notes, so bind it only to loopback or a private Tailscale address.
Requests from web pages (any `Origin` header) are rejected.

Clients can label their notes with an `X-Second-Brain-Source` header:
```sh
claude mcp add -s user -t http second-brain http://HOST:8089/mcp -H "X-Second-Brain-Source: claude-code"
```
```toml
[mcp_servers.second-brain]
url = "http://HOST:8089/mcp"
http_headers = { "X-Second-Brain-Source" = "codex" }
```

## Gateway API contract
Expected endpoints:
- `POST /api/remember` with `{"content": "...", "tags": ["..."], "force": false}`
- `POST /api/recall` with `{"query": "...", "limit": 10, "project": "optional", "tags": ["optional"]}`
- `GET /api/recent?limit=20&project=optional&tags=comma,separated`
- `GET /api/projects?limit=200`
- `POST /api/forget` with `{"id": "..."}`

Expected response shape:
- Ack responses: `{"ok": true, "id": "...", "created_at": "...", "updated_at": "..."}`
- List responses: `{"ok": true, "results": [ ...notes ]}`

Note shape consumed by MCP:
- `id`, `content`, `tags`, `source`, `created_at`, `updated_at`, optional `rank`

## Project namespacing
Project tools namespace memories with tag `project:<name>`.

Current behavior:
- `recall_for_project` requests gateway-side filtering via `project`.
- `recent_for_project` requests gateway-side filtering via `project`.
- `list_projects` uses gateway endpoint `/api/projects`.

Backward compatibility:
- If the gateway does not support these filters/endpoints yet, MCP falls back to client-side filtering of recent/recall results. Authentication failures (401/403) stop immediately without fallback; errors identify the failing endpoint and suggest checking `SECOND_BRAIN_TOKEN`.

## Security notes
- Do not expose your gateway on the public internet without auth.
- Use `SECOND_BRAIN_TOKEN` for the gateway bearer auth, over Tailscale or TLS. Keep it in protected MCP client configuration and restart the MCP process after changes.
- Legacy API-key headers remain supported; bearer auth takes precedence if the legacy header is named Authorization (case insensitive). Explicit bearer authentication prevents netrc credentials from replacing the token while preserving proxy support.
- Token loading trims surrounding whitespace and an optional `Bearer ` prefix; whitespace-only values count as unset. A bare authentication scheme (for example `Bearer` with no token) or a repeated one (`Bearer Bearer`) is rejected as a misconfiguration, as is whitespace inside the token. Non-Latin-1 and embedded C0/DEL control characters are rejected without displaying the token; C1 controls (U+0080–U+009F) are rejected anywhere, including surrounding whitespace.
- Run tests with `PYTHONPATH=src python -m unittest discover -s tests -v`.
- This MCP bridge intentionally avoids storing DB credentials; it only calls your gateway.
- If gateway secret-guard blocks a note, you can intentionally override with `force=true` in `remember`/`remember_for_project`.

The client uses the MCP 1.x `FastMCP` API; its dependency is constrained to `mcp[cli]>=1.30.0,<2` to keep fresh installations compatible.

## Process lifetime and cleanup

Each stdio client session owns its MCP server process. A server with open stdin
and a live client parent is expected to wait, even when idle. Ending a terminal
or disconnecting a user interface does not prove that the underlying client or
SSH session has ended. With `ssh -T`, there is no pseudo-terminal hangup to rely
on: the client must close the SSH channel/process it started.

The MCP SDK shuts down on stdin EOF (both pipes and Unix sockets). On macOS and
Linux, a daemon watchdog additionally checks the direct parent every 0.5 seconds.
It captures the parent's PID and, when inspectable, creation-time identity at
startup; the PID is recorded before the slower imports, so a client lost while
the server is still loading is noticed too. If that parent changes or disappears, the server exits immediately,
including blocked worker threads. A client that was PID 1 at startup remains a
valid parent, including container entrypoints and init-managed direct children.
The parent-loss fallback uses a hard exit rather than waiting on Python shutdown
hooks; it cannot roll back an HTTP operation already accepted by the gateway.
There is no idle timeout for live client sessions.
The watchdog applies to newly started servers after updating the package.
On Windows and other platforms, only the SDK's normal EOF shutdown applies.

Install/update the package to register the cleanup entry point and its `psutil`
dependency. The reaper never loads gateway credentials or makes HTTP requests:

```sh
second-brain-mcp-reap                       # dry-run: list eligible PIDs only
second-brain-mcp-reap --terminate --grace 5  # explicit cleanup
```

`python -m second_brain_mcp.reaper` is an equivalent invocation. Cleanup is
conservative: it requires macOS/Linux ownership information, matching real and
effective user IDs, PPID 1, and an exact server entry point or Python module
command. It also verifies PID 1's name and executable identify systemd, init, or
launchd. If PID 1 is an application/container client, or its identity cannot be
verified, both dry-run and termination refuse with exit status 2 before scanning.
The init check runs once before the scan and again immediately before each signal;
if it fails then, nothing further is signalled and the exit status is 2. It skips unrelated
commands, servers with PPIDs other than 1, zombies, and processes it cannot inspect. It rechecks ownership, parent, command, and process
identity before each signal; `psutil` also checks for PID reuse. Explicit cleanup
sends SIGTERM, waits the grace period, then sends SIGKILL only to remaining
eligible orphans and waits again. It never signals a process group, client, or
SSH daemon. Output contains PIDs/actions, not command lines or environments.
Exit status is 1 on signalling errors or surviving eligible processes, and 2 for
invalid arguments, unverified PID-1 init identity, or unsupported ownership
semantics.

This PPID-1 policy does not find orphans adopted by a non-PID-1 subreaper such as
`systemd --user`. It also cannot distinguish an orphan from a service deliberately
launched directly by a real init: do not use it to manage init/socket-activated
services; confirm ownership against the dry-run listing before termination.
The watchdog preserves legitimate direct-init parents and detects later
reparenting to subreapers; older servers may still require owner-reviewed cleanup.

### Remote stdio and SSH keepalives

Preserve any existing remote launcher/environment arguments, and make liveness
options explicit in the MCP client's SSH arguments so they do not depend on a
particular user's SSH config. For example:

```sh
ssh -T -o BatchMode=yes -o ConnectTimeout=8 \
  -o ServerAliveInterval=30 -o ServerAliveCountMax=3 \
  remote-host exec second-brain-mcp
```

These encrypted-channel probes detect an unresponsive server in approximately
90 seconds. They do not expire an idle connection whose peer is still healthy,
and they do not replace closing the SSH child when the client session ends.
Keep `TCPKeepAlive` enabled, but OS TCP keepalive timers alone may take hours.
An administrator can separately consider `ClientAliveInterval 60` and
`ClientAliveCountMax 3` in sshd configuration to detect an unreachable client
from the server side; this package never edits host configuration.

Neither an ESTABLISHED socket nor a terminal-less parent proves that a session
is stale. Correlate both endpoints, client ownership, and session records first.
The reaper intentionally has no live/stale-parent kill mode: a missing socket in
one process snapshot can also reflect permissions, shared SSH connections, or
a race. If the peer is lost, SSH liveness checks should end the channel and the
server should exit on EOF or parent loss. Healthy retained sessions must be
closed by their owning client. If one client process owns multiple identical
MCP connections, check duplicate server registrations and session teardown in
that client rather than killing by age.

### Instructions for agents and calling sessions

- Start one server per client session and retain the child process handle. Use
  `exec` in launch wrappers so a temporary shell does not become the owner.
- When the session ends, close its MCP stdin, wait for exit, and terminate then
  kill only that session's own child if graceful shutdown fails. For remote
  stdio, close and reap the local SSH child too; do not detach it with `nohup` or
  leave it running in the background.
- After a crash, inspect `second-brain-mcp-reap` in dry-run mode. Coordinate
  cleanup timing with the session owner before using `--terminate`.
- A large process count with live parents requires inspecting/closing the
  owning client sessions. Do not substitute age thresholds or blanket `pkill`
  commands for ownership checks; the orphan reaper deliberately leaves these
  processes alone.
