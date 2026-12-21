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
Type=simple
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

## TUI Keybindings

| Key | Action |
| :--- | :--- |
| `0` | Show all tools |
| `1` / `2` / `3` / `4` | Filter by `Claude` / `Codex` / `Agy` / `OpenCode` |
| `w` | Toggle `WAIT` only filter |
| `s` | Cycle sort (`STATE`, `TOKENS`, `CTX`, `UPTIME`, `TOOL`) |
| `t` | Toggle daemons (`app-server`, `opencode serve`) |
| `d` or `Enter` | Toggle bottom detail pane (cmdline, prompt, tokens, child processes) |
| `v` | Open **Conversation Modal** (recent turns for selected session) |
| `c` | Copy `resume` command to clipboard (OSC 52) |
| `h` | Toggle between **Live** and **History** (exited sessions in SQLite) |
| `/` | Search/filter by name, model, cwd, git branch, or PID (`Esc` clears) |
| `Space` | Pause / resume live refresh |
| `k` | Send `SIGTERM` to selected PID (press `k` again within 3s to confirm) |
| `q` | Quit |

## Project Structure

```text
src/agent_top/
├── app.py                  # Textual TUI application + ConversationModal
├── backfill.py             # Historical importer (--backfill) from native logs
├── cli.py                  # CLI entrypoint (--list, --json, --history, --backfill, --serve, --web)
├── db.py                   # SQLite history store (sessions + samples, WAL mode)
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
