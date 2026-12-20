<div align="center">

<img src="assets/logo.svg" alt="System Operator Logo" width="128" height="128" />

# System Operator 1.2.0

**A universal plugin & MCP server to control your local system cleanly.**

[![License: MIT](https://img.shields.io/badge/License-MIT-0EA5E9.svg?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-2563EB.svg?style=flat-square)](#requirements)
[![MCP](https://img.shields.io/badge/MCP-Any%20Agent%20%2F%20LLM-38BDF8.svg?style=flat-square)](#install)

</div>

---

System Operator uses shell and file tools for local work, browser tools for web pages, and Windows UI Automation for native apps. Desktop actions default to background delivery where supported. Works with **Antigravity, Claude Code, Gemini CLI, Cursor, Codex, Windsurf, Cline, VS Code**, or any MCP-compatible LLM.

## Requirements

- **OS:** Windows 10 / 11
- **Runtime:** [`uv`](https://docs.astral.sh/uv/) (manages Python 3.11+ and dependencies automatically)

```powershell
# Install uv via WinGet
winget install --id=astral-sh.uv -e

# Or via PowerShell
powershell -ExecutionPolicy ByPass -c "irm https://astral.sh/uv/install.ps1 | iex"
```

> Restart your terminal or AI client after installing `uv` so it is available on `PATH`.

## Install

<details open>
<summary><b>Option 1 — PowerShell Installer (Antigravity, Claude Code, Gemini CLI, Codex, Cursor)</b></summary>

```powershell
git clone https://github.com/lowdevco/system-operator.git
cd system-operator

# Antigravity (default)
.\scripts\install-local.ps1

# Or target another agent: claude | gemini | codex | cursor | mcp-json
.\scripts\install-local.ps1 -Agent claude
```

If PowerShell blocks running `.ps1` scripts on your machine, run with `-ExecutionPolicy Bypass`:

```powershell
powershell -ExecutionPolicy Bypass -File .\scripts\install-local.ps1

# Or with a target agent (antigravity | claude | gemini | codex | cursor | mcp-json)
powershell -ExecutionPolicy Bypass -File .\scripts\install-local.ps1 -Agent claude
```

</details>

<details>
<summary><b>Option 2 — Any MCP Client (Zero-Clone via <code>uvx</code>)</b></summary>

Add this to your client's MCP config (`claude_desktop_config.json`, `.mcp.json`, Cursor, Windsurf, Cline, VS Code, etc.) and pair with [AGENTS.md](AGENTS.md) / [SKILL.md](skills/system-operator/SKILL.md):

```json
{
  "mcpServers": {
    "desktop": {
      "command": "uvx",
      "args": [
        "--from",
        "git+https://github.com/lowdevco/system-operator#subdirectory=server",
        "system-operator-mcp"
      ]
    }
  }
}
```

</details>

<details>
<summary><b>Option 3 — Antigravity / Claude / Gemini CLI Native Plugin Install</b></summary>

- **Antigravity:** `agy plugin install https://github.com/lowdevco/system-operator` (or copy into `.agents/plugins/system-operator/`)
- **Claude Code:** `claude --plugin-dir ./system-operator` (uses `.claude-plugin/plugin.json` + `.mcp.json`)
- **Gemini CLI:** `gemini extensions install https://github.com/lowdevco/system-operator` (uses `gemini-extension.json` + `GEMINI.md`)
- **Codex CLI (`~/.codex/config.toml`):** Set `startup_timeout_sec = 30` under `[mcp_servers.desktop]` (run `.\scripts\install-local.ps1 -Agent codex` to print the exact TOML block)

</details>

## Tools

| Category | MCP Tools |
| :--- | :--- |
| **Inspect & Wait** | `health_check`, `list_apps`, `list_windows`, `capture` (`ax` \| `som` \| `vision`, `query` with section expansion, `region`, `ocr`, `popups`), `wait_for` (`text`, `text_gone`, `visual_change`, `tree_change`, `abort_on`), `focus_window`, `launch_app` |
| **Interact** | `act` (`click`, `type_text`, `press_key`, `set_value`, `scroll` with `until_text`, `drag`, `hover`, `file_dialog`; returns a diff of what changed), `run_steps` (validated batches, or long `plan_file` runs with a resumable ledger) |

### Faster desktop tasks in 1.2.0

Use one `run_steps` call for a known sequence. This example assumes the target app has a Search field and a matching result. Replace the window ID and labels with values from your initial `capture`.

```json
{
  "window_id": "0x1234",
  "steps": [
    {"tool": "set_value", "args": {"name": "Search", "text": "Quarterly report"}},
    {"tool": "wait_for", "args": {"text": "Quarterly report.pdf", "timeout_ms": 5000}}
  ],
  "query": "Quarterly report.pdf"
}
```

- A batch validates arguments up front and stops on failure. `completed_steps` counts successes, `attempted_steps` includes the failed step, and `stopped_at` is zero-based. Earlier changes remain in place.
- Read the final observation before requesting another capture. Use `observe_after=false` to omit it. For individual actions, use `capture_after=false` or set `settle_ms` from 0 to 2000 for delayed updates.
- Use `focus_window` to change the batch target. A `capture` step takes a local accessibility snapshot without returning an intermediate tree. For more than 15 steps, use a [resumable plan](skills/system-operator/references/long-tasks.md). The server checks the window every 15 steps or sooner when the safety limit requires it.
- `file_dialog` requires a single picker owned by the requested window. It verifies the filename and leaves overwrite prompts for you.

**Human control.** During desktop actions, a steady blue border marks the window. The pointer shows the target and the control bar moves away from clicks. Use Pause, Resume or Stop on the bar, or press physical **Esc** to stop further input. A separate thread handles Esc. Read-only captures do not activate the overlay. Windows capture exclusion is requested before the overlay is shown.

**Upgrading.** Restart the desktop MCP server or reload your client after updating. Check `health_check` for version `1.2.0`.

**Timing log.** The server records durations and gaps between calls without screen text in `%LOCALAPPDATA%\system-operator\timings.jsonl`. Gaps can include client processing, model time and idle time. Summarize the log with `python scripts/timings.py`.

Optional environment variables:

| Variable | Effect |
| :--- | :--- |
| `SYSTEM_OPERATOR_OVERLAY=0` | Disable glow, pointer, control bar and Esc stop |
| `SYSTEM_OPERATOR_CONTROL_BAR=0` / `SYSTEM_OPERATOR_ESC_STOP=0` | Disable only the control bar / only the Esc stop |
| `SYSTEM_OPERATOR_PARK_CURSOR=0` | Leave the real pointer where foreground clicks landed (default: put it back) |
| `SYSTEM_OPERATOR_PASTE_MIN_CHARS=120` | Text at least this long is pasted via the clipboard (restored afterwards) instead of typed |
| `SYSTEM_OPERATOR_TIMINGS=0` / `SYSTEM_OPERATOR_TIMINGS_FILE=path` | Disable or relocate the local timing log |
| `SYSTEM_OPERATOR_TEXT_ONLY=1` | Omit images for text-only models behind routers like OmniRoute |
| `SYSTEM_OPERATOR_ALLOW_SENSITIVE=1` | Opt into sensitive-window prompts |

## Diagnostics & Tests

```powershell
python .\scripts\doctor.py

uv sync --directory .\server --extra dev
uv run --directory .\server --extra dev pytest -v
```

---

<div align="center">

Built by [@lowdevco](https://github.com/lowdevco) · [MIT License](LICENSE)

</div>
