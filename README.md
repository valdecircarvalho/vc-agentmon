# vc-agentmon (`vcagentmon`)

An `htop`/`btop`-style terminal UI (TUI) for monitoring live AI coding agent sessions on Linux — supporting **Claude Code**, **OpenAI Codex CLI**, **Antigravity CLI (`agy`)**, and **OpenCode** side-by-side, with local **SQLite history**.

## Features

- **Unified Live Dashboard**: Tracks all running `claude`, `codex`, `agy`, and `opencode` processes, including active child process trees (`bash`, `docker`, `pytest`, etc.) for accurate CPU% and RAM usage.
- **Native Metadata Enrichment** (read-only):
  - **Claude Code**: reads `~/.claude/sessions/<pid>.json` (`name`, `status`, `sessionId`, `cwd`), CLI flags (`--model`, `--effort`, `-n`), and incrementally tails `~/.claude/projects/.../<sessionId>.jsonl` for token counts (`input`, `output`, `cache`) and prompt previews.
  - **Codex CLI**: distinguishes interactive `pts/*` sessions from `app-server` / `code-mode-host` daemons and correlates them with `~/.codex/state_5.sqlite` (`title`, `first_user_message`, `model`, `reasoning_effort`, `tokens_used`, `git_branch`).
  - **Antigravity CLI (`agy`)**: matches `/proc/<pid>/fd/*` (`presence/<conversation_id>.lock`) 1:1 against `~/.gemini/antigravity-cli/conversation_summaries.db` (`title`, `preview`, `step_count`, `not_fully_idle`, `parent_conversation_id`).
  - **OpenCode**: monitors `opencode serve` / TUI processes and reads `~/.local/share/opencode/opencode.db` (`session_v2`).
- **SQLite Persistence**: records active and exited sessions (`EXITED` with peak CPU, peak RAM, total tokens, prompt preview, and duration) plus periodic metric samples in `~/.local/share/agent-top/history.db` (48h sample retention).
- **CLI Modes**: interactive TUI, `--list` table snapshot, `--json` dump, and `--history` viewer.

## Requirements

- Linux (`/proc` filesystem)
- Python `>= 3.11`
- `uv` (recommended) or `pipx` / `pip`

## Installation

### Using `uv` (recommended)

```bash
git clone https://github.com/valdecircarvalho/vc-agentmon.git
cd vc-agentmon
uv tool install --editable .
```

This installs the `vcagentmon` command into `~/.local/bin/vcagentmon`.

### Using `pipx`

```bash
pipx install git+https://github.com/valdecircarvalho/vc-agentmon.git
```

## Usage

```bash
vcagentmon              # Start interactive TUI (default 1.5s refresh)
vcagentmon -i 1.0       # Custom refresh interval (seconds)
vcagentmon --list       # Print live snapshot table and exit
vcagentmon --history    # Show exited sessions from SQLite history
vcagentmon --json       # Dump live sessions as JSON
vcagentmon --serve      # Run 24/7 background SQLite collector + web dashboard (port 8765)
vcagentmon --web        # Run web dashboard only (reading SQLite)
```

## TUI Keybindings

| Key | Action |
| :--- | :--- |
| `0` | Show all tools |
| `1` / `2` / `3` / `4` | Filter by `Claude` / `Codex` / `Agy` / `OpenCode` |
| `s` | Cycle sort (`CPU`, `MEM`, `UPTIME`, `TOOL`, `TOKENS`) |
| `t` | Toggle daemons (`app-server`, `opencode serve`) |
| `d` or `Enter` | Toggle bottom detail pane (cmdline, prompt, tokens, child processes) |
| `h` | Toggle between **Live** and **History** (exited sessions in SQLite) |
| `/` | Search/filter by name, model, cwd, git branch, or PID (`Esc` clears) |
| `Space` | Pause / resume live refresh |
| `k` | Send `SIGTERM` to selected PID (press `k` again within 3s to confirm) |
| `q` | Quit |

## Project Structure

```text
src/agent_top/
├── app.py                  # Textual TUI application
├── cli.py                  # CLI entrypoint (--list, --json, --history)
├── db.py                   # SQLite history store (sessions + samples)
├── models.py               # AgentSession & ChildProc dataclasses
└── collectors/
    ├── __init__.py         # Process scanner & dispatcher
    ├── proc_utils.py       # ProcessTreeTracker, /proc helpers, git branch, RO SQLite
    ├── claude.py           # Claude Code collector
    ├── codex.py            # Codex CLI collector
    ├── agy.py              # Antigravity CLI collector
    └── opencode.py         # OpenCode collector
```

## License

MIT — see [LICENSE](LICENSE).
