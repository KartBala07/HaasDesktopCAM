# Haas Desktop Mill CAM

Upload a `.step` or `.stp` part and get Haas-formatted G-code for a Haas Desktop Mill
(3-axis, X 6 in, Y 10 in, Z 3 in, manual tool changes) cutting machinable wax, acetal, HDPE,
acrylic or ABS. Only STEP files are supported: STL and DXF are not accepted.

It runs a preflight check, recognises features, ranks the ways the part can sit on the
machine with an orientation advisor, plans operations for holding the stock in a **vise** or
on a **sacrificial board**, posts one combined program or one program per tool, checks the
finished G-code text, and writes a tool setup and touch-off sheet and a printable report. A
Guides sidebar walks you through the website steps and the machine steps in order, with the
job's own values (stock size, grip depth, tools, deepest cut) shown beside them. The app has
dark and light themes.

**Independent tool, not affiliated with Haas Automation. This software can be wrong. A clean
check does not make a program safe. Follow the first-run procedure below, with your instructor
or shop lead if this is a shared machine.**

## Run

```
uv run python -m haascam
```

Then open http://127.0.0.1:8765. The server listens on this computer only and has no accounts.
Jobs and the tool library are kept in `data/`. Sample parts are in `samples/`
(`uv run python -m haascam.samples` rebuilds them). Tests: `uv run pytest`.

## Web version

The same app can run as a static website, with no server. The Python code runs inside the
browser, so STEP files are never uploaded.

- Rules only. It never calls Claude and never asks for a key.
- Jobs and tool calibrations are saved in that browser. Clearing the site's data deletes them.
- The first visit downloads about 44 MB. Large or curved parts take 2 to 3 times longer than
  the desktop app.
- G-code can differ slightly from the desktop app's, because a toolpath may start at another
  point on the same curve. The same checks run on it. Calibrate, simulate and dry run it the same way.
- Only one tab can use it at a time.

```
uv run python web/build.py   # makes site/
uv run python web/check.py   # tests site/ in headless Chrome
```

## Connect Claude (optional)

```
ant auth login   # or set ANTHROPIC_API_KEY, ant CLI: https://platform.claude.com/docs/en/cli-sdks-libraries/cli/quickstart
```

Restart the app afterwards. The app never asks for, stores or logs a key. Claude calls cost
money; the job's execution log shows each call, its tokens and an estimated cost.

Without credentials everything still works in **rules mode**: fixed rules plan the job, text is
generated from the job data, and no model is called. The app says so.

Optional environment variables: `HAASCAM_SONNET_MODEL`, `HAASCAM_HAIKU_MODEL`,
`HAASCAM_SONNET_EFFORT` (default `medium`), `HAASCAM_HAIKU_EFFORT` (default `low`),
`HAASCAM_DATA` (data folder).

## What the AI can and cannot do

It can summarise the part, reinterpret features that geometry marked as ambiguous, choose the
operation order, tools and cutting values, audit the program, suggest repairs, reword the setup
sheet and answer questions.

It cannot write G-code, raise the spindle or feed limits, remove or downgrade a finding from
the software checker, override the export block, or change a job by answering a question.
Its choices are ids and numbers that ordinary code checks and clamps. Its text is shown in the
app and report but never placed in a program.

What is sent to the Claude API: feature measurements, STEP header text and file name, tool
library data, settings, the generated G-code (long runs shortened) and your questions. The STEP
file and mesh are not sent.

## Which model does what

| Task | Runs on |
|---|---|
| STEP metadata and unit summary, G-code syntax review, setup sheet wording | Haiku |
| Simple shop-floor questions | Haiku |
| Questions about changing speeds, feeds or depths, collisions, crashes, alarms | Sonnet |
| Geometry review with nothing ambiguous, no undercuts, 12 features or fewer | Haiku |
| Any other geometry review | Sonnet |
| Machining strategy, G-code audit, resolving findings | Sonnet |

A Haiku task that fails or reports low confidence is tried once on Sonnet. A failed Sonnet task
falls back to rules, never to Haiku. The log records what actually ran: `sonnet`, `haiku` or
`rules`. If a Sonnet request is declined, the API may serve it with a fallback model; the log
shows the model name the API reported.

## Workholding and stock size

- **Vise**: the stock is clamped in the jaws on parallels. The program leaves the grip depth
  plus 0.10 in of stock under the finished part: the grip stock that stays in the jaws, and a
  0.10 in gap so the jaw tops stay at least 0.10 in below the finished part's bottom and out of
  the cutter's path. After cutting, turn the part over and face off the grip stock as a second
  setup. The app does not program that second setup.
- **Sacrificial board**: the stock is fixed to a spoilboard and held by tabs. The program cuts
  through the stock into the board and keeps clear of the board's underside.
- The job's **Table to stock underside** is the distance from the table to the stock underside
  (vise bed plus parallels, or the board thickness). The checks use it to see whether every
  tool fits under the spindle and clears the jaw tops. If you take the stock out for a dry run,
  put it back and check the grip and G54 again.
- The **stock plan** shows the minimum stock size that works for the chosen workholding and the
  current stock size, including the stock margin and facing allowance. The program assumes
  exactly the current block. If your block is bigger, raise the stock margin and top allowance
  until the numbers match it, then press Re-analyze.

## Limits enforced

- Travel X 6.00, Y 10.00, Z 3.00 in. There are only about 3.2 in between the table and the
  spindle nose, so with the tool stickout and the fixture (vise plus parallels, or board) a
  part near 3 in tall cannot be machined. A tall vise leaves less room for longer tools; the
  orientation advisor and the checks tell you when that happens.
- Spindle 1500 to 15000 RPM. Feed at most 140 in/min.
- ER11 collet: shank at most 7 mm (0.276 in). One tool at a time, changed by hand. No coolant.
- Errors block export and have no override. Warnings must be acknowledged.

## Control settings to check

These come from the Haas NGC manual for the **full-size mills**. Confirm each one on your
Desktop Mill before relying on it.

| Setting | Needed | Why | Status |
|---|---|---|---|
| 9 Dimensioning | Match the program: INCH for G20, METRIC for G21 | The control alarms on a mismatch | From the NGC manual, confirm on the Desktop Mill |
| 15 H and T code agreement | May be ON | Programs always use H equal to T (alarm 332 otherwise) | From the NGC manual, confirm on the Desktop Mill |
| 113 Tool change method | Manual | `M06` then stops and prompts for the tool | From the NGC manual, confirm on the Desktop Mill |

If the machine alarms on `M06`, turn off "emit M06" in the job settings. The program still
stops with `M00` for each tool change.

Warm the spindle up after it has been idle, following your machine's own manual.

## First run of any program

1. Check the report: every finding, the unmachined list, stock size and fixture height.
2. Set up and touch off each tool as the setup sheet says. Set H equal to T.
3. Simulate the program in Graphics on the control.
4. Dry run above the part: raise the work offset (or remove the stock) so nothing can cut,
   keep your hand near feed hold, and watch every move. Restore the offset afterwards.
5. Cut wax first. Only then cut the real material, with rapids and feed overrides turned down.

Stop the machine and ask for help after any crash, alarm, smoke or broken tool. Never bypass a
door interlock or an alarm.

## Known limitations

- 3-axis from +Z only, and the app programs one setup. Undercuts and side holes are flagged,
  not machined.
- No automatic second side, no tapping, no threads, no engraving.
- With the default tools the outside outline can be cut on parts up to about 0.96 in thick
  (T19, the long-reach 1/4 in end mill). Thicker parts, and deep small holes, are listed as not
  machined.
- Cutting values are conservative starting points, not proven on your machine.
- The checker is a software simulation on a grid. It uses the vise jaw height and the
  spoilboard limit from your job settings, but knows nothing about clamps, tool holder
  position errors or a wrong touch-off.
- After you edit operations, the AI audit is not re-run; earlier AI points then need your
  acknowledgement.
- Jobs are kept until you delete their folders in `data/jobs/`.
- Single user on one computer.
