# Troubleshooting & Error Codes

| Code / Symptom | Meaning & Next Step |
| :--- | :--- |
| `stale` | The handle (`sN:idx`) was superseded by a full `capture()`, changed/removed during `since="latest"`, vanished from the live UI tree, or an image `snapshot_id` for `coordinate_space="image"` expired/is missing. Run `capture()` again and use the new handle/snapshot. |
| `background_unavailable` | Action/target cannot use background delivery (e.g., `drag`, `hover`, coordinate `click`/`type_text`, right/middle/multi-clicks, `type_text` with `press_enter=True` or non-empty append without `ValuePattern`, `scroll` lacking `ScrollPattern`/wheel HWND, or `press_key` pinned to `delivery_mode="background"`). Re-issue with `delivery_mode="foreground"` (or `delivery_mode=None` on `press_key`) if visible focus is acceptable. |
| `verification_failed` | `set_value` wrote to a non-password control, but read-back did not match (common on Electron/React controlled inputs). Escalate to `type_text(element=..., clear_first=True, delivery_mode="foreground")`. |
| `read_only` | Target control's `ValuePattern.CurrentIsReadOnly` is `true`. Check whether an unlock/edit toggle is needed or the field isn't editable. |
| `input_failed` | `SendInput`, shortcut resolution, or wheel scroll failed—or foreground `type_text` read-back showed synthetic keystrokes were swallowed (`escalation.recommended == "native_io"`). Verify key tokens (or stop retrying GUI typing and use native file/CLI tools on `native_io`). |
| `not_found` | Window, `app`, or element matching `name`/`automation_id`/`role` was not found, or an element index is missing in the snapshot. Check `list_windows(include_minimized=True)`, verify `window_id`, or broaden `capture(query=..., max_depth=32, max_elements=500)`. |
| `invalid_args` | Invalid handle format, `since` (use `"latest"`), `region` (`[x,y,w,h]` with `w,h > 0`), `coordinate`/`[x,y]` out of image bounds, `scroll` `amount <= 0`, `ax`-only `snapshot_id` passed to `coordinate_space="image"`, or invalid/empty/>15 `run_steps`. |
| `uipi_denied` | Target window runs elevated (Admin) or is a protected/anti-cheat (PPL) process returning `ERROR_ACCESS_DENIED`, while the MCP server is standard integrity. Windows UIPI blocks automated input. Ask the user to handle it directly or run at matching integrity. |
| `blocked_sensitive_app` | Target matches a password manager, Windows Security, UAC, BitLocker, or credential broker (`SYSTEM_OPERATOR_ALLOW_SENSITIVE=1` required to opt in, though OS Secure Desktop still blocks automated input). Ask the user to complete sensitive steps directly. |
| `blocked_safety` | Shortcut or typed payload matched a hard-blocked pattern (OS lock screen, `ctrl+alt+del`, destructive shell pipes/`rm`, `shutdown`, private keys). Use safe native tools or ask the user. |
| `observation_required` | Reached `max_mutations_without_capture` (`SYSTEM_OPERATOR_MAX_UNOBSERVED_ACTIONS`, default `20`) mutations without observing the UI. Call `capture()` to re-ground before continuing. |
| `loop_detected` | Same target and delivery mode hit `max_consecutive_noops` (`SYSTEM_OPERATOR_MAX_CONSECUTIVE_NOOPS`, default `3`) consecutive `suspected_noop` outcomes. Stop repeating that rung—climb the ladder or switch to file/CLI tools. |
| `budget_exceeded` | Session hit `max_total_actions` (`SYSTEM_OPERATOR_MAX_ACTIONS`, default `0` = unlimited). Summarize progress and ask the user before starting a new session. |
| `launch_failed` | `launch_app` could not start the executable/URI/shortcut (`subprocess.Popen`/`os.startfile`) or the process exited non-zero before opening a window. Check path/args or run via shell if appropriate. |
| `timeout` | `wait_for` exceeded `timeout_ms` (up to `300000` ms) before all requested conditions (`visual_change`, `text_gone`, `text`) succeeded. Re-capture to inspect current state. |
| `focus_failed` | Windows refused `SetForegroundWindow` (Secure Desktop/`Winlogon`, locked screen, or focus-stealing restrictions). Verify `health_check()` (`interactive_desktop: true`) and ask the user to unlock or focus the app. |
| `unsupported_platform` | Native driver v0.1.0 currently implements Windows 10/11 only. |

## Common Behavioral Symptoms

- **`set_value` returns `confirmed` yet search/Submit doesn't trigger (WhatsApp, Steam, Electron/WebView2):** UIA `ValuePattern`/`WM_SETTEXT` updated the underlying text without firing JS `input`/`keyup` listeners. Use `type_text(..., clear_first=True, delivery_mode="foreground")`.
- **`capture_source: "screen_crop"` or `details.occluded_screen_crop: true`:** GPU-accelerated surface failed `PrintWindow` while covered, so `screen_crop` saw an overlapping window. Call `focus_window(window_id=..., raise_window=True)` before `som`/`vision` captures, or use `scroll(..., delivery_mode="foreground")`.
- **`truncated: true` or missing controls in deep CEF/Electron trees:** Raise `max_elements` (up to `500`, which expands the BFS node budget) and pass `query="..."` alongside `max_depth=32`.
- **`scroll(until_text=...)` returns `ok: true` when item wasn't found:** Always inspect `details.found` and `details.at_end`. Increase `amount` (up to `15`) or escalate to `delivery_mode="foreground"` on custom list widgets.
