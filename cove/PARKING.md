# Parking projects in Tend

Termlings that are kept open "so I don't forget the project" cost RAM, PTYs and,
on aws-dev, a running agent. Parking moves the project into Tend (the to-do app
at dashboard.kirancodes.me/tend) and closes the
termlings; unparking brings them back where they were. Agent sleep
(`cove-sleep.py`) already frees an idle agent's RAM but keeps the termling on
the board; parking is for projects you want off the board entirely.

## Use

- Open: right-click a termling → **Park in Tend…**, or Cmd+F `park`.
- Pick: tick every termling in the project. Related, idle ones start ticked.
- Note: idle Claudes write their own; the rest get a Haiku draft. Edit, ⌘↩.
- Return: Cmd+F `unpark …`, or **Unpark** on the project's card in Tend's
  Parked view (Lists → Parked: a canvas of one card per parked project).

Cove polls Tend once a minute for unpark requests; only the Mac that parked a
project acts on them. Busy termlings are marked in the picker, since parking
stops them mid-turn.

## What gets stored

- Tend task: someday, tagged `parked`, reviewed in 14 days. It holds the note,
  each termling's note and a ```cove-park block for resuming.
- Archive in `~/.cove/parked/<slug>/`: each termling's screen, scrollback,
  note and facts.

The block's fields are in the dashboard's `tend/docs/parked-projects.md`.

Unpark relaunches each termling under its old session name. The Cove then
restores its name, position and frame. Unpark types `cove_profiles.py resume claude <id>`
into it, which resumes on an agent-profile account with usage left (plain
`claude --resume <id>` through `cove-remote attach` on a remote host). Last, it sets the task
active again.

## Why this shape

From the research sweep (2026-12-05):

- A ready-to-resume note (where I stopped, what's open, the next action) removes
  attention residue (Leroy & Glomb 2018) and a specific plan stops an unfinished
  goal intruding (Masicampo & Baumeister 2011). Implementation intentions,
  d ≈ 0.27–0.66 (Sheeran et al. 2024). So the note is required and confirmed.
- Automatic context beats self-written notes about 2× (Parnin & DeLine 2010).
  Restoring the working set helps too (Mylyn, Kersten & Murphy 2006). So park
  keeps the archive and exact resume commands, not only a summary.
- Out of sight is out of mind (Malone 1983; Whittaker & Sidner 1996). Loose
  spatial grouping beats lists for re-finding (Data Mountain, a 3D page-layout study, Robertson et al. 1998), while strict
  structure rots (Shipman & Marshall 1999). So Tend's Parked view is a canvas
  of project cards, not a list or a graph.
- Unreviewed stores lose trust (Allen's Getting Things Done); backlogs become
  graveyards (Basecamp's Shape Up). So
  spaced review: each card's **Keep parked** button doubles the wait before
  the next review, and after 3 keeps the card asks "still want this?"
