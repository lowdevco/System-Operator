<div align="center">

<img src="assets/logo.svg" alt="System Operator Logo" width="128" height="128" />

# System Operator

**An Antigravity plugin to control your local system cleanly.**

[![License: MIT](https://img.shields.io/badge/License-MIT-0EA5E9.svg?style=flat-square)](LICENSE)
[![Platform](https://img.shields.io/badge/Platform-Windows%2010%20%2F%2011-2563EB.svg?style=flat-square)](#requirements)
[![MCP](https://img.shields.io/badge/MCP-Local%20Stdio-38BDF8.svg?style=flat-square)](#tools)

</div>

---

System Operator pairs hybrid task routing with a local Windows UI Automation MCP server — using CLI/files and browser tools first, and stepping in with background-first desktop control (plus a pulsing Antigravity-blue overlay & cursor) only when a native app needs it.

## Requirements

- **OS:** Windows 10 / 11
- **Runtime:** [`uv`](https://docs.astral.sh/uv/) (manages Python 3.11+ and dependencies automatically)

## Install

<details open>
<summary><b>Option 1 — PowerShell Local Installer (Windows)</b></summary>

```powershell
git clone https://github.com/lowdevco/system-operator.git
cd system-operator
.\scripts\install-local.ps1
```

Installs into `%USERPROFILE%\.gemini\config\plugins\system-operator`. Restart or toggle **System Operator** in Antigravity **Customizations > Installed**.

</details>

<details>
<summary><b>Option 2 — Antigravity CLI / Workspace Plugin</b></summary>

```bash
agy plugin install https://github.com/lowdevco/system-operator
```

Or drop this repository into `.agents/plugins/system-operator/` inside any workspace.

</details>

## Tools

| Category | MCP Tools |
| :--- | :--- |
| **Inspect & Wait** | `health_check`, `list_apps`, `list_windows`, `capture` (`ax` \| `som` \| `vision`, `region`, `popups`), `wait_for` (`text`, `text_gone`, `visual_change`), `focus_window`, `launch_app` |
| **Interact** | `hover`, `click`, `set_value`, `type_text`, `press_key`, `scroll` (`until_text`), `drag`, `run_steps` |

Set `SYSTEM_OPERATOR_OVERLAY=0` to disable the visual border glow & cursor, or `SYSTEM_OPERATOR_ALLOW_SENSITIVE=1` to opt into blocked sensitive-window prompts.

## Diagnostics & Tests

```powershell
python .\scripts\doctor.py

uv sync --directory .\server --extra dev
uv run --directory .\server pytest -v
```

---

<div align="center">

Built by [@lowdevco](https://github.com/lowdevco) · [MIT License](LICENSE)

</div>
