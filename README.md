# vc-agentmon (`vcagentmon`)

A lightweight terminal UI (TUI) and web observability dashboard for monitoring live AI coding agent sessions on Linux — supporting **Claude Code**, **OpenAI Codex CLI** (multi-account via `CODEX_HOME`), **Antigravity CLI (`agy`)**, and **OpenCode** side-by-side, backed by a local **SQLite** database.

## Features

- **Ultra-Light `/proc` Collector**: Scans `/proc/<pid>` directly without heavy process-tree walks (~1–2% CPU in steady state).
- **Native Metadata & Quota Enrichment** (read-only):
  - **Claude Code**: reads `~/.claude/sessions/<pid>.json`, CLI flags (`--model`, `--effort`, `-n`), incrementally tails `~/.claude/projects/.../<sessionId>.jsonl` for `IN` / `OUT` / `Cache` tokens, `CTX%`, last action (`tool:Bash`, `thinking`, `reply`), and reads cached `5h` / `7d` rate limits from `~/.cache/vcagentmon/claude-quota.txt`.
  - **Codex CLI**: detects multiple accounts via `CODEX_HOME` (e.g. `~/.codex` + `~/.codex-*`), correlates TTY sessions with `state_5.sqlite` (`threads`), tails `rollout-*.jsonl` for `IN` / `OUT` / `CTX%`, and tracks `5h` / `7d` quotas per account.
  - **Antigravity CLI (`agy`)**: matches `/proc/<pid>/fd/*` (`presence/<conversation_id>.lock`) 1:1 against `conversation_summaries.db` and reads real user prompts from `~/.gemini/antigravity-cli/history.jsonl`.
  - **OpenCode**: monitors `opencode serve` / TUI processes and reads `~/.local/share/opencode/opencode.db` (`session_v2`, `session_message`, `session_part`).
- **`WAIT` Detection**: Highlights sessions that finished a reply or tool call and are waiting for user input/approval.
- **SQLite Persistence & Backfill**: Stores active and exited sessions plus periodic samples in `~/.local/share/agent-top/history.db` (WAL mode, safe for concurrent TUI + Web access). Import historical sessions from native logs with `vcagentmon --backfill`.
- **Web Observability Dashboard (`--serve` / `--web`)**:
  - Light/Dark SaaS UI with fixed sidebar quotas (`5h` & `7d` with exact reset date/time).
  - KPI cards (`Active Agents`, `Tokens & Cache Hit %`, `API Equivalent Cost & Cache Savings`, `Attention Queue`).
  - `7×24` hourly activity heatmap + **53-week GitHub-style Contributions Graph**.
  - Semi-circle quota/cache gauges, active-vs-busy timeline chart, model doughnut, and top projects breakdown.
  - Paginated History (`100` per page with `Prev`/`Next`) and clickable **Session Replay** modal with **Copy Resume Command**.
- **TUI Resume Copy (`c`)**: Copies the exact `resume` command (`claude --resume`, `codex resume`, `agy --conversation`, `opencode -s`) via OSC 52 clipboard.

## Requirements

- Linux (`/proc` filesystem)
- Python `>= 3.11`
- `uv` (recommended) or `pipx` / `pip`

## Installation

```bash
git clone https://github.com/valdecircarvalho/vc-agentmon.git
cd vc-agentmon
uv tool install --editable .
```

This installs the `vcagentmon` command into `~/.local/bin/vcagentmon`.

## Usage

```bash
vcagentmon              # Start interactive TUI (default 2.5s refresh)
vcagentmon -i 2.0       # Custom refresh interval (seconds)
vcagentmon --list       # Print live snapshot table and exit
vcagentmon --history    # Show exited sessions from SQLite history
vcagentmon --backfill   # Import historical sessions from native tool logs into SQLite
vcagentmon --backfill --refresh  # Also recompute tokens/model of sessions already imported
vcagentmon --cleanup    # Back up the DB, then delete finished rows without a session id (stop the service first)
vcagentmon --json       # Dump live sessions as JSON
vcagentmon --serve      # Run 24/7 background SQLite collector + web dashboard (port 8765)
vcagentmon --web        # Run web dashboard only (reading SQLite)
```

### 24/7 Background Service (`systemd --user`)

Create `~/.config/systemd/user/vcagentmon.service`:

```ini
[Unit]
Description=vcagentmon 24/7 AI agent collector & web dashboard
After=network.target

[Service]
Type=notify
NotifyAccess=main
WatchdogSec=90
ExecStart=%h/.local/bin/vcagentmon --serve --host 0.0.0.0 --port 8765 --interval 10
Restart=always
RestartSec=3

[Install]
WantedBy=default.target
```

Enable and start:

```bash
systemctl --user daemon-reload
systemctl --user enable --now vcagentmon.service
```

`Type=notify` + `WatchdogSec` let systemd restart the service if the collector stops recording; `Type=simple` still works.
`GET /healthz` returns `200` while snapshots are being recorded and `503` once the last one is over 60s old.
Logs: `journalctl --user -u vcagentmon` for the service, `~/.local/state/agent-top/tui.log` for the TUI (`VCAGENTMON_LOG_LEVEL=DEBUG` for more).

### One recorder at a time

Any number of TUIs can run next to the service. All of them collect and display, but only the process holding
`history.db.writer.lock` writes snapshots (the TUI shows `REC` when it is the one). If it exits, another takes over.

### Configuration (optional)

`~/.config/agent-top/config.toml`:

```toml
[storage]
samples_retention_hours = 48
samples_downsample_after_hours = 6   # older samples are reduced to one per minute

[web]
allowed_hosts = []                   # extra names used to open the dashboard; IPs, localhost and the hostname always work

[pricing]                            # USD per 1M tokens; the key is a fragment of the model name
"glm-5.3" = { input = 0, output = 0, cache_read = 0, cache_write = 0 }

[context_window]
"glm-5.3" = 128000

[alerts]
enabled = false
wait_seconds = 120
context_pct = 85
quota_remaining_pct = 10
desktop = true                       # notify-send
webhook_url = ""                     # POSTs tool, session name, rule and value
```

Models without a known price show no estimated cost, unless the tool itself reports one (OpenCode).

## TUI Keybindings

| Key | Action |
| :--- | :--- |
| `0` | Show all tools |
| `1` / `2` / `3` / `4` | Filter by `Claude` / `Codex` / `Agy` / `OpenCode` |
| `w` | Toggle `WAIT` only filter |
| `s` | Cycle sort (`STATE`, `TOKENS`, `CTX`, `CPU`, `UPTIME`, `TOOL`) |
| `t` | Toggle daemons (`app-server`, `opencode serve`) |
| `d` or `Enter` | Toggle bottom detail pane (cmdline, prompt, tokens, child processes) |
| `v` | Open **Conversation Modal** (recent turns for selected session) |
| `c` | Copy `resume` command to clipboard (OSC 52) |
| `h` | Toggle between **Live** and **History** (filters, search, details, `v` and `c` work in both) |
| `/` | Search/filter by name, model, cwd, git branch, or PID (`Esc` clears) |
| `Space` | Freeze / resume the display (recording continues) |
| `k` | Send `SIGTERM` to selected PID (press `k` again within 3s to confirm) |
| `q` | Quit |

## Project Structure

```text
src/agent_top/
├── alerts.py               # Optional desktop/webhook alerts
├── app.py                  # Textual TUI application + ConversationModal
├── backfill.py             # Historical importer (--backfill) from native logs
├── cli.py                  # CLI entrypoint (--list, --json, --history, --backfill, --serve, --web)
├── db.py                   # SQLite history store (sessions + samples, WAL mode)
├── config.py, log.py       # config.toml and logging
├── recorder.py             # Who records, sampling and maintenance cadence
├── writer_lock.py          # One writer process per database
├── pricing.py              # Cost estimates and context windows per model
├── models.py               # AgentSession & ChildProc dataclasses
├── transcript.py           # Recent turns reader & resume command builder
├── web.py                  # Stdlib HTTP server, JSON APIs & embedded Web UI
└── collectors/
    ├── __init__.py         # /proc process scanner & dispatcher
    ├── proc_utils.py       # Fast /proc helpers, git branch, read-only SQLite
    ├── claude.py           # Claude Code collector + quota reader
    ├── codex.py            # Multi-account Codex CLI collector + quota reader
    ├── agy.py              # Antigravity CLI collector + history.jsonl prompts
    └── opencode.py         # OpenCode collector
```

## License

MIT — see [LICENSE](LICENSE).
