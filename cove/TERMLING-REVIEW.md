# Termling review

`review_termlings` inventories the board and opens the review panel, docked on
the right edge of the Cove window. It never types into a terminal, changes focus,
or closes anything. Use `dry_run=true` to return the same inventory without
publishing or opening UI.

**Shift+Cmd+R** (Shift+Ctrl+R) toggles the panel; the small tab on the right
edge opens it too. Drag its inner edge to resize it. The board stays usable
beside it: the panel takes the mouse only over itself, and the keyboard only
after Shift+Cmd+R or a click on it (a click on the board hands keys back).
Opened by an agent, it doesn't take the keyboard.

Each termling is a card: live thumbnail, name, agent, project, idle time, Git
state (uncommitted, unpushed, unknown), remote host, a keep/check/close pill and
a one-line reason (hover for all facts, right-click for the raw record). Tabs
filter **Check** (close and check proposals), **Keep** and **All**. Moving the
selection flies the camera to that termling and highlights it; it never focuses
the terminal or approves anything. Hiding the panel leaves the view where it is.

- Up/Down (or `j`/`k`) move the selection. Space selects or deselects closing it.
  The round toggle on a card does the same.
- **Select clear cases** selects only deterministic, clear close cases.
  Uncommitted, unpushed, or uncertain work requires an individual selection,
  even when an agent proposes closing it. Busy terminals cannot be selected.
- Enter or **Close N selected** asks once; a second press records consent and
  invokes the shared Python closing implementation. Nothing is preselected.
  Escape backs out of the confirm, or hides the panel.
- Closing re-checks every fact against the review's fingerprint, and live
  agents' screens change within minutes. So opening a review older than two
  minutes takes a fresh one, the header shows the review's age (amber past ten
  minutes), **Refresh review** takes one on demand, and every apply is followed
  by a refresh. A refresh is a plain deterministic review: it drops an agent's
  refined check proposals and clears selections.

## Agent workflow

1. Call `review_termlings`. Inspect `inventory`, `counts`, `ptys`, and `slots`.
2. Handle only records with `deterministic_verdict: "check"`. Supply an optional
   `decisions` array on a subsequent call. Each entry requires `id` (stable
   `cove-N` session), the record's `fingerprint`, `verdict`, and a one-line
   `reason` grounded in the returned facts. Changed facts reject refinements.
3. The tool opens the panel. The user selects closures and applies them.
   Alternatively, after UI consent, `close_termlings({"ids":["cove-N"]})`
   uses the same approvals and archive path. The MCP has no consent parameter.

Rules keep busy work, notifications requesting the user, ordinary shells,
and parents with live children. Dirty or unpushed repositories, unanswered
questions, usage limits, crashes, missing evidence, and ambiguous endings need
checking. Automatic close proposals require explicit completion evidence, at
least one hour idle, no pending attention, and clean, published work. A Stop
hook alone is not completion. Sleeping-agent banners preserve the agent kind;
sleep itself does not prove the task finished.

## Facts and limits

Git probes use `--no-optional-locks`, never fetch, and run once per host/cwd.
Unpushed counts include all local refs and detached HEAD against cached remote
refs. They can conservatively overcount after a push performed elsewhere.
Missing remote refs, an unborn HEAD, inaccessible directories, and failed SSH
probes are unknown. Reachable remote hosts are queried with noninteractive SSH;
disconnected hosts are not awakened. These probes run with four workers.

Activity uses PTY-output timestamps plus agent hooks. The native exporter stores
Unix output time in frame-header word 15; cursor blink and repaint do not change
it. Older exporters leave it zero, so old idle history can remain unknown.

macOS PTYs are counted from allocated `/dev/ttysNNN` devices against
`kern.tty.ptmx_max`. XNU creates those devices on allocation and removes them on
last close ([tty_ptmx.c](https://github.com/apple-oss-distributions/xnu/blob/main/bsd/kern/tty_ptmx.c)).
No probe opens a PTY. The board polls resource usage every 15 seconds and warns
at 85%. Spawn checks for two available PTYs, recognizes ENXIO launch failures,
and diagnoses resource exhaustion again after a board-registration timeout.

The running kitty publishes `{pid, used, limit}` in `/tmp/cove/capacity.json` on
slot allocation/removal. Only a matching kitty PID is trusted. Before deploying
that exporter, an operator can supply `COVE_SLOT_LIMIT=1024` to the MCP and Godot
launch environment; otherwise the legacy limit is explicitly unknown. The MCP
never guesses a running binary's limit from edited C source. Full capacity yields
`board full: N of N slots`. PTY exhaustion yields
`out of ptys: N of M in use; close termlings (review_termlings) or raise kern.tty.ptmx_max`.

`COVE_MAX=1024` comes from upstream commit `d4787e532`. All kitty slot-indexed
queues use that constant. Godot groups and importer lists are dynamic. IOSurfaces
are allocated as a pair per slot, with per-terminal Godot importers; there is no
matching 256-entry surface pool. `COVE_DETACHED_MAX=64` only bounds native detached
window watchers; the process-tree traversal guard of 256 is per session. Neither
limits the number of board termlings.

## Closing and archival

Approvals bind a review UUID, stable session, kitty PID, attach PID, and a hash
of screen, Git state, output time, notification state, and live children. They
expire after 30 minutes. Numeric pane IDs are not accepted as closing targets.
A new review, reused window, new output, new child, changed work, or resumed busy
state prevents an old approval from closing it. Closing rechecks before and
after archival. Concurrent close workers serialize on a file lock. Approval is
consumed before archival and cannot be replayed after a failure.

Each approved session is archived under
`~/.cove/archive/YYYY-MM-DD/cove-N-<unique>/`:

- `screen.txt`: full visible screen, untruncated.
- `scrollback.txt`: kitty's entire retained screen and scrollback, untruncated.
- `metadata.json`: facts, parent/children and lineage record, approval, timestamp.
- `result.json`: successful close result.

Files and directories are flushed before process termination. Archive errors
stop closure. Only the selected abduco session is ended, then any remaining
matching kitty window is closed. Remote sessions use `cove-remote kill` first.
Children are never closed implicitly. A partial failure retains the archive and
returns an error; success is reported only after the local session and window
are gone. This is an archive of retained terminal history, not a repository
backup or recovery of already-truncated scrollback. Work can change between the
last check and process termination; the flow does not freeze processes or Git.

## Deployment — requires user approval

During initial development, no deployment, kitty/Godot restart, native rebuild,
or live closure was performed. The approved live follow-up is recorded below. The worktree was rebased onto `refs/heads/cove`, including the
lead's already-deployed 1024-slot cap.

Files to integrate from `cove-triage`:

- Backend: `cove/mcp/cove_mcp.py`, `cove_review.py`, `cove_resources.py`.
- UI: `cove/scripts/Cove.gd`, `TermlingReview.gd`, `TermCritter.gd`.
- Native telemetry: `kitty/cove.c`, `kitty/child-monitor.c`, `kitty/screen.h`.
- Docs: this file, `cove/README.md`, `cove/skills/cove/SKILL.md`, and
  `cove/skills/cove-team/SKILL.md`.
- Tests: `cove/tests/test_termling_review.py`, `test_termling_review.gd`, and
  `fixtures/termling-review/`.

After the user approves integration into the live checkout:

1. Restart/reconnect agent MCP servers to load the Python modules and new tools.
2. For **UI-only testing**, reload Godot with `cove/reload.sh`. This is enough for
   the panel, keyboard/mouse controls, thumbnails, resource warning, and shared
   Python Apply path. No kitty restart is needed for UI changes. Until native
   telemetry lands, supply the confirmed slot cap with `COVE_SLOT_LIMIT=1024`;
   activity missing from older exporters remains uncertain.
3. For **full native telemetry**, build using `./dev.sh build` (not `setup.py`),
   then use `cove/reload-kitty.sh` with the user's approval. This additional
   rebuild is for runtime capacity publication and PTY-output timestamps, not
   another cap increase. Confirm `capacity.json` names the current kitty PID.
4. Sync repository skill docs to installed skill locations through the usual
   skill installation workflow. Installed live skills were not edited here.
5. Call `review_termlings`; inspect cards and thumbnails, test Up/Down/space, and
   verify the camera follows the selection. Dismiss without Apply to test without closures.
   Test archival/closing only on an explicitly selected disposable termling.

## Validation

```sh
python3 -m unittest discover -s cove/tests -p test_termling_review.py
godot --headless --log-file /tmp/cove-review-test.log --path cove \
  --script res://tests/test_termling_review.gd
COVE_SLOT_LIMIT=1024 python3 cove/mcp/cove_review.py --dry-run > /tmp/cove-review.json
```

The synthetic fixture includes state, screens, and lineage. Tests cover the
classifier, actual Git repos, dirty/untracked/unpushed work, stale and absent
consent, individual-vs-group approval, review replacement, output timestamps,
archive failure, changed work during archival, non-cascading closure, reused
identities, resource thresholds, and full-board spawn preflight. The Godot test
uses a fake worker: keyboard/selection/Apply never close a live termling.
Native changes passed `clang -fsyntax-only` using the existing build flags.
The integrated Godot scripts passed parsing in an isolated test project. The
headless environment emits a macOS certificate-store warning; UI assertions pass.

Read-only live dry run, 2026-12-02: **260 termlings; close 0, keep 147, check 113;
522/999 PTYs; 260/1024 slots**. The slot count is the legacy board-state estimate. The limit was supplied explicitly from the
lead's deployed-cap confirmation. All screen reads succeeded. It identified 119
sleeping agents; 41 remote Git locations were unavailable. Conservative proposals
were not refined into closures, published to the live board, or approved.

## Approved live follow-up

The lead deployed `6e1ed679a` and rebuilt/reloaded kitty. The subsequent resource
poll fix uses wall-clock deadlines, reads current kitty capacity immediately,
and refreshes PTY results as soon as the worker finishes. It uses an explicit
system Python and logs worker failures to `/tmp/cove/review-worker.log`.
The reported unknown counters had recovered before investigation; the former
render-delta timer and delayed result refresh were reproduced in synthetic tests.
The original multi-minute delay was not reproduced.

The live Godot reload was verified by a Cove screenshot showing **522/999 PTYs**
and **260/1024 slots**. Kitty remained PID **45479**; no termling was closed.
The shell reload wrapper exited without leaving Godot running in the tool
session; Godot was restored with a detached process using the same launch config.

Report delivery previously only appended mailbox text. It emitted no wakeup,
the idle-parent nudge required all siblings to stop, and `wait` skipped messages
predating the call. Reports now have a separate delivery pump and durable
receipts. Live testing also found that the parent's scrolled viewport hid its
current prompt; delivery checks the underlying buffer without scrolling it.
The lead confirmed receipt of `cb2ff31c69bb74f607cdc4d5f017d487`, also verified in
its Claude transcript. Nine new Python report tests and the resource-poll UI
regressions pass, alongside the existing 24 review tests.

Only the two new review sections were merged into the installed skill versions,
with their existing content preserved (skills commit `de40e2b`).

Long reports are recorded by Claude inside a `pasted_content` wrapper. The
receipt checker recognises that wrapper within real user-message records;
final report `38393294b2c655056fbb99f648460756` exercised this path live.
