# Long and repetitive tasks (plan files)

Use this for work that takes dozens or hundreds of steps: entering many rows, applying the same edit to many items, or drawing. Every model turn costs seconds, while a step costs a fraction of one. So work out the steps once, with a script, and let `run_steps` run them.

## 1. Measure first

Never guess positions, sizes or values.

- Take one `capture(app=..., mode="som")` (or `ocr=True` on canvas apps) and read the work area and every control you will use. Image-pixel positions go with `coordinate_space="image"` and that capture's `snapshot_id`.
- Prefer names and `automation_id`s over pixels when the controls have them. They survive layout changes.
- For anything that depends on how the app renders (brush width, row height, list paging), do one small test step, capture, and measure the result.

## 2. Write the plan with a script

Generate a JSON array of steps, in the same shape as `run_steps` steps, and write it to a file:

```json
[
  {"tool": "click", "args": {"name": "New row"}},
  {"tool": "type_text", "args": {"name": "Amount", "text": "42.00", "clear_first": true, "delivery_mode": "foreground"}},
  {"tool": "press_key", "args": {"keys": "ctrl+s"}}
]
```

Steps without `window_id`/`app`/`element` run in the window of the first targeted step (or the window `launch_app` opened). The whole plan is validated before any input is sent; a typo fails the call with nothing done.

## 3. Run it in checkpoints

```json
{"plan_file": "D:\\work\\steps.json", "ledger_file": "D:\\work\\ledger.json", "window_id": "0x1A2B", "checkpoint_every": 4}
```

- Each call runs up to `checkpoint_every × 15` steps, with local AX checkpoints every 15 steps or sooner if required by the action limit, then returns one observation. Look at it. If it's right, call again with the same two files to continue. `next_step` and `done` report progress.
- The ledger records progress after every step. If a run is interrupted mid-step, the next call returns `plan_step_unconfirmed` instead of guessing. Capture the app, then pass `resolve_pending="landed"` (the step took effect) or `"none"` (it did not).
- A changed plan needs a new ledger file (`ledger_mismatch`).
- On a failed step the run stops there. Fix the cause in the app, then call again to retry from `next_step`.
- Esc or the control bar's Stop halts the plan at the next step (`stopped_by_user`).

Before a long plan, tell the user how many steps it has. Afterwards, check the result against the goal and plan only the remaining gaps.
