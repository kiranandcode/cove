<h1 align="center"><img width="60%" src="docs/logo.png" alt="Hyperdrive" /></h1>

Idea: when your head is going faster than your hands, type anyway.

Hyperdrive is a transparent window for running many Claude Code agents at
once from the keyboard. Type a line as fast and as messily as you like and
hit Enter. A small model decodes it into one clean instruction, which shows
up as a card. Enter runs the card as its own agent, and you are already
typing the next line. Answers come back as tiles; rate them good or bad, or
reply.

<!-- demo: paste the webm here -->
(demo video coming)

<p align="center"><img width="100%" src="docs/board.png" alt="the board: input line, decoded cards, agent tiles, answer panel" /></p>

## How it works

There are two processes. `Hyperdrive.gd` is the window, a Godot 4.6 app.
`hyperdrived.py` is a Python daemon the window starts and restarts. They
talk through files in `/tmp/cove/hyperdrive`: the window drops requests in
`inbox/`, and the daemon writes `state.json` every second.

Each line goes through three steps.

1. Decode. The daemon runs Claude Haiku on the raw line, with the titles,
   folders and last requests of the agents already running, so "that
   one" or a mangled project name resolves. It returns a title, a folder,
   an instruction, and a kind: research or build.
2. Card. The decoded instruction waits as a card. Enter does what the card
   says; ⌘Enter flips research to build or back. A card must have been on
   screen for 0.35 s before Enter runs it, so a key meant for the line
   can't fire a card that appeared under it.
3. Run. Each card is a headless `claude -p` session. Research agents only
   read. Build agents edit and run things, in auto permission mode, in the
   card's folder. Six run at once; the rest queue.

Cards are listed in the order you typed them, or (C-t) in the order they
finished decoding; with a tile selected, that project's cards come first.
Either way the card on top is the one Enter runs, Esc drops and ⌘Enter
flips, and it only changes when you act; when it does change, Enter waits a
moment before running the new one.

A line's target is fixed at its first key: a new agent, the selected tile,
or your home agent (⌘H). The decoder may suggest that a line was meant for
another agent, but it never re-routes one. ⌘Z takes back the last thing you
ran, within 30 seconds.

## The Cove

Hyperdrive was built beside [Cove](https://github.com/kiranandcode/cove),
a board of live terminals. With Cove running:

- ⌘O hands the selected agent to a Cove terminal. It is the same
  conversation, now interactive.
- ⌘P pulls it back once it goes idle.
- ⌘I lists every agent in the Cove, Claude or Codex, live or parked, and
  brings one in as a tile. Type to filter the list. A message to a parked
  one wakes it first.
  Replies are typed into its terminal. Text and Enter are sent separately,
  because Claude Code reads both in one write as a paste.

Without Cove, those three keys do nothing and the rest works.

## Momentum

Typing builds energy and Enter adds a burst. Energy drives the screen
(ribbons, shake, shoggoths) and the music. It decays over about nine
seconds, and the streak counter only fades after four quiet seconds, so
sending a prompt never feels like a stop.

<p align="center"><img width="100%" src="docs/surge.png" alt="the same board mid-burst" /></p>

Music (⌘M) is off on first launch. `music.py` renders 4-bar loops with
numpy once: pad, hats, kick, bass, arp, lead. 126 BPM, A minor, no vocals,
because lyrics measurably hurt typing. The window layers them by energy,
each entering on a beat and leaving over two bars. Every key plays a note
from the chord under it, snapped to the next 16th. Typing speed opens a
filter. Each send is a drop. Keep the energy up for two bars and the track
shifts up a gear, to 141 and then 159 BPM, a whole tone higher each time.
It comes back down slowly.

On macOS, Spotify Learn runs in the background. It reads the current track
from the desktop app and estimates BPM from 16-second windows of local
Spotify output. It stores the track, segment times, BPM and typing cadence
in `~/Library/Application Support/Hyperdrive/spotify.sqlite3`. Audio stays
in memory. Pauses, seeks and track changes discard incomplete measurements.
Quiet passages and irregular rhythms can leave gaps.

⌘⇧S cycles through Learn, Match and Off. Learn leaves Spotify playback alone.
In Match, each key adds a bright rhythmic accent over the song. The same
shake value that moves the window drives the strength and speed of the accents.
Match takes the sound for each hit from recent attacks in the playing song.
It picks brighter slices for taps and bass-rich slices for sends, preserving
their stereo position and pitch. The Mach 1 flash and each 25-key streak
trigger a three-hit sixteenth-note fill. Until a suitable attack is available,
Match accents the current passage. The short audio buffer lives in memory.

The main shoggoth and the swarm step through their sprite sheets in whole
beats. Ribbons, tile motion and the rhythm lane use the same playback phase.
Typing controls intensity. Percussion has 6 dB of extra gain before peak
limiting. The audio renderer timestamps each tap,
fill hit and send on its playback clock. Those timestamps drive the caret
sparks and expanding rings, including each separate hit of a fill.
Match also lifts the volume with typing speed and returns to your volume at idle.
While you are typing, it switches near the end of a track
to a learned passage whose BPM and observed typing cadence fit your pace.
Songs play at their original speed. Closing the window returns Match to
background learning. Select Off to stop indexing.

BPM capture requires local Spotify playback, macOS 14.2 or newer, and the
Xcode Command Line Tools. Allow Automation and System Audio Recording if
macOS prompts. Spotify Connect playback on another device supplies no local audio.

Voice (⌘D) records your microphone with ffmpeg and transcribes it locally
with a resident `whisper-server`. A phrase joins the line you are typing; it
is never sent without Enter.

At home, ⌘D instead listens through a voice-training helper (`Voice.gd`
talks to it on 127.0.0.1:47321) that measures pitch and resonance against
targets. It is passive: there is no key to hold. Your voice is a ribbon in
the background waves, its height your pitch against the target lines, while
you talk. A phrase that passes goes into the line, a near miss goes in
marked, and a miss waits for C-y. Passing takes are chopped into grains,
snapped to the chord and played on the beat in the music (⌘⇧M turns that
off). Without the helper, ⌘D is plain dictation.

## Reading answers without stopping

The answer panel steps through the newest answer a paragraph at a time. The
current paragraph sits at a fixed line with the last one above it, and each
stays up for its reading time (250 words a minute, between 1.5 and 8
seconds). Typing slows it down rather than stopping it, and a bar beside the
paragraph fills as its time runs out. A paragraph you typed through almost
entirely comes round again once at the end. New text in a response glides
into view by itself, unless you've just scrolled. With no tile selected, it reads the unread
answers to you, oldest first, without changing where your typing goes.

Smooth scrolling and one-word-at-a-time speed reading both measurably hurt
reading, so it does neither. Highlighting is sparse on purpose: outcomes in
green, failures in red, open questions and "needs" in amber, numbers and
file paths. Agents are asked to put the outcome in their first line.

## Beat lane

With Spotify playing, flat tabs ride a lane along the bottom on the song's
beats, Guitar Hero style. Any key taps: letters, Tab, Enter, so ordinary
typing plays it. A missed tab greys out and the combo halves; nothing else
happens. Where the beats fall comes from the song's own audio
(`spotify_beats.m`, a private CoreAudio tap that saves nothing), never from
your keys, so the lane is in time from the first tab. macOS asks once for
System Audio Recording. ⌘G turns it off.

## Keys

| Key | Does |
| --- | --- |
| Enter | send the line; on an empty line, run the top card |
| ⌘Enter | run the top card the other way (research ↔ build) |
| Esc | clear the line, or drop the top card |
| Tab | select a tile; typing then goes to it |
| ⌘J | next new answer |
| ⌘→ ⌘← | good / bad |
| ⌘O ⌘P ⌘I | to Cove, pull back, bring in |
| ⌘H | make the selected agent home |
| ⌘D ⌘M | voice, music |
| ⌘G | beat lane on / off |
| ⌘⇧S | Spotify Learn / Match / Off |
| ⌘Z | undo the last run |
| ⌘⌫ | dismiss the selected tile |
| ⌘F, ⌘= ⌘- | full screen, size |
| C-t | order cards as typed, or as they finished decoding |
| C-. C-, | pause the reader, back a paragraph |
| C-l C-r | newest unread paragraph, replay what you missed |
| C-= C-- | read faster, slower |
| ⌘/ | every key |

Emacs line editing works too: C-a, C-e, C-k, C-w, C-b, C-f.

## Running it

You need Godot 4.6, Python 3 with numpy, and the `claude` CLI logged in.
If `~/.local/bin/agent-profile` exists, agents run through it, and it
picks an account with usage left. Otherwise they run as plain `claude`. Voice needs ffmpeg,
whisper.cpp's `whisper-server`, and a model at
`~/models/whisper/ggml-large-v3-turbo-q5_0.bin`.

```sh
./run.sh
```

The window remembers its screen, position, size and the half-typed line.
Editing `Hyperdrive.gd` or `Music.gd` reloads the window after a parse
check, and editing `hyperdrived.py` reloads the daemon once nothing is in
flight.

| Variable | Default |
| --- | --- |
| `HYPERDRIVE_DIR` | `/tmp/cove/hyperdrive` |
| `HYPERDRIVE_CWD` | `~/Documents/code`, where agents run unless a card names a folder |
| `HYPERDRIVE_MAX` | 6 agents at once |
| `HYPERDRIVE_MIC` | Jabra, then AirPods, then the built-in mic |

No API key is used. Every model call goes through the `claude` CLI on a
subscription login.
