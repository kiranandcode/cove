"""Follow the local Spotify player and learn a tempo library for Hyperdrive."""
import json
import os
from pathlib import Path
import re
import sqlite3
import subprocess
import tempfile
import threading
import time

HERE = Path(__file__).resolve().parent
LIBRARY = Path.home() / "Library/Application Support/Hyperdrive"
URI = re.compile(r"spotify:track:[a-zA-Z0-9]{22}")
PLAYER = """
function run(args) {
    const app = Application("com.spotify.client");
    if (!app.running()) return JSON.stringify({state:"closed"});
    const state = app.playerState();
    if (args[0] === "volume") {
        if (app.soundVolume() === Number(args[1])) app.soundVolume = Number(args[2]);
        return "";
    }
    if (state !== "playing") return JSON.stringify({state});
    const track = app.currentTrack(), uri = track.id();
    if (args.length) {
        if (uri !== args[0] || track.duration()/1000 - app.playerPosition() > 5) return "";
        app.playTrack(args[1]);
        const start = Number(args[2]);
        if (start >= 5) {
            for (let i = 0; i < 10; i++) {
                delay(0.1);
                const next = app.currentTrack().id();
                if (next === args[1]) {
                    if (app.playerState() === "playing" && app.playerPosition() < 3)
                        app.playerPosition = start;
                    break;
                }
                if (next !== uri) break;
            }
        }
        return "";
    }
    return JSON.stringify({state, uri, volume:app.soundVolume(), title:track.name(), artist:track.artist(),
        position:app.playerPosition(), duration:track.duration()/1000});
}
"""


def player(*args):
    command = ["/usr/bin/osascript", "-l", "JavaScript", "-e", PLAYER, *args]
    result = subprocess.run(command, text=True, capture_output=True, timeout=6)
    if result.returncode:
        error = result.stderr
        if "-1743" in error:
            raise RuntimeError("Allow Spotify in Privacy & Security → Automation")
        raise RuntimeError("Spotify desktop unavailable")
    return json.loads(result.stdout) if not args else None


def open_library(directory):
    directory.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(directory / "spotify.sqlite3")
    db.execute("""CREATE TABLE IF NOT EXISTS tracks (
        uri TEXT PRIMARY KEY, title TEXT NOT NULL, artist TEXT NOT NULL,
        bpm INTEGER, keys INTEGER NOT NULL DEFAULT 0, seconds REAL NOT NULL DEFAULT 0)""")
    db.execute("""CREATE TABLE IF NOT EXISTS segments (
        uri TEXT NOT NULL REFERENCES tracks(uri), start REAL NOT NULL, end REAL NOT NULL,
        bpm INTEGER NOT NULL, keys_per_second REAL, PRIMARY KEY(uri,start))""")
    return db


def tempo_helper(directory):
    source, plist = HERE / "spotify_tempo.m", HERE / "spotify_tempo.plist"
    effect = HERE / "spotify_fx.m"
    exe = directory / "spotify-tempo"
    if exe.exists() and exe.stat().st_mtime >= max(p.stat().st_mtime for p in (source, effect, plist)):
        return exe
    fd, tmp = tempfile.mkstemp(dir=directory)
    os.close(fd)
    try:
        subprocess.run(["/usr/bin/clang", "-mmacosx-version-min=14.2", "-fobjc-arc", "-O2",
                        str(source), str(effect), "-framework", "AudioToolbox", "-framework", "Foundation", "-framework", "CoreAudio", "-framework", "Accelerate",
                        "-Xlinker", "-sectcreate", "-Xlinker", "__TEXT", "-Xlinker", "__info_plist",
                        "-Xlinker", str(plist), "-o", tmp], check=True, capture_output=True, timeout=60)
        os.replace(tmp, exe)
    finally:
        Path(tmp).unlink(missing_ok=True)
    return exe


def choose(db, current, rate, recent):
    """Rank by target tempo and observed keys/second; prefer songs outside recent history."""
    target = min(175, 85 + 8 * rate)
    rows = db.execute("""SELECT t.uri, s.start, s.bpm, s.keys_per_second, t.keys, t.seconds
        FROM segments s JOIN tracks t ON t.uri=s.uri WHERE t.uri != ?""", (current,))

    def score(row):
        uri, start, bpm, segment_rate, keys, seconds = row
        learned_rate = segment_rate
        if not learned_rate and seconds >= 10:
            learned_rate = keys / seconds
        cadence = min(24, 2 * abs(learned_rate - rate)) if learned_rate else 0
        return (uri in recent, abs(bpm - target) + cadence, start, uri)

    best = min((row for row in rows if URI.fullmatch(row[0])), key=score, default=None)
    return (best[0], best[1]) if best else None


def control(path):
    try:
        data = json.loads(path.read_text())
        if data["mode"] in ("learn", "match"):
            if 0 <= time.time() - data["at"] < 5:
                return data
            return {"mode": "learn", "at": 0, "keys": 0}
    except (OSError, ValueError, KeyError, TypeError):
        pass
    return None


class Spotify:
    def __init__(self, path, directory=LIBRARY):
        self.path, self.directory = path, directory
        self.status = "starting"
        self.stopping = threading.Event()
        self.db = self.probe = self.previous_input = None
        self.uri = ""
        self.recent = []
        self.rate = self.last_tick = self.position = self.since = self.retry = 0
        self.detail = ""
        self.base_volume = self.applied_volume = None
        self.shake = None
        self.shake_retry = 0
        self.shake_build = self.shake_bpm = None
        self.probe_start = self.probe_keys = self.probe_seconds = 0

    def stop_probe(self):
        if self.probe is not None:
            self.probe.kill()
            self.probe.communicate()
            self.probe = None

    def stop_shake(self):
        if self.shake is not None:
            self.shake.stdin.close()
            try:
                self.shake.wait(timeout=2)
            except subprocess.TimeoutExpired:
                self.shake.kill()
                self.shake.wait()
            self.shake = None

    def update_shake(self, now, bpm):
        if self.shake is not None and self.shake.poll() is not None:
            if self.shake.returncode:
                self.shake_retry = now + 30
            self.stop_shake()
        if now < self.shake_retry:
            self.status = "shake unavailable · " + self.status
        else:
            executable = tempo_helper(self.directory)
            build = executable.stat().st_mtime_ns
            if self.shake is not None and build != self.shake_build:
                self.stop_shake()
            if self.shake is None:
                self.shake = subprocess.Popen([executable, "--shake", self.path], stdin=subprocess.PIPE, bufsize=0)
                self.shake_build = build
                self.shake_bpm = None
            if bpm != self.shake_bpm:
                try:
                    self.shake.stdin.write(bytes([bpm]))
                    self.shake_bpm = bpm
                except BrokenPipeError:
                    self.stop_shake()

    def reset(self):
        self.stop_shake()
        self.stop_probe()
        self.uri, self.detail = "", ""
        self.rate = 0
        self.previous_input = None

    def volume(self, observed=None):
        if observed is None:
            if self.applied_volume is not None and self.applied_volume != self.base_volume:
                player("volume", str(self.applied_volume), str(self.base_volume))
            self.base_volume = self.applied_volume = None
            return
        if self.applied_volume != observed:
            self.base_volume = self.applied_volume = observed
        # Typing adds up to nine slider points above the listener's baseline.
        lift = round(min(1, self.rate / 10) * 9) if self.rate >= 1 else 0
        target = max(0, min(100, self.base_volume + lift)) if self.base_volume else 0
        if abs(target - observed) >= 2 or (not lift and target != observed):
            player("volume", str(observed), str(target))
            self.applied_volume = target

    def measure(self, now, position, remaining):
        if self.probe is None:
            if now >= self.retry and remaining >= 18:
                built = time.monotonic()
                executable = tempo_helper(self.directory)
                self.probe_start = position + time.monotonic() - built
                self.probe_keys = self.probe_seconds = 0
                self.probe = subprocess.Popen([executable], stdout=subprocess.PIPE,
                                              stderr=subprocess.PIPE, text=True)
                self.retry = time.monotonic() + 35
                self.detail = "measuring BPM"
            return
        if self.probe.poll() is None:
            if now > self.retry:
                self.stop_probe()
                self.detail = "audio capture timed out"
            return
        out, err = self.probe.communicate()
        self.probe = None
        bpm = int(out.strip() or 0)
        if 60 <= bpm <= 200:
            with self.db:
                self.db.execute("INSERT OR REPLACE INTO segments VALUES(?,?,?,?,?)",
                                (self.uri, self.probe_start, self.probe_start + 16, bpm,
                                 self.probe_keys / self.probe_seconds if self.probe_seconds else None))
                self.db.execute("""UPDATE tracks SET bpm=(SELECT bpm FROM segments WHERE uri=?
                    ORDER BY bpm LIMIT 1 OFFSET (SELECT count(*)/2 FROM segments WHERE uri=?))
                    WHERE uri=?""", (self.uri, self.uri, self.uri))
            self.detail = "%d BPM" % bpm
            self.retry = now
        else:
            self.detail = err.strip()[:90] or "waiting for a steady beat"
            self.retry = now + (15 if err else 2)

    def tick(self):
        ctl = control(self.path)
        if ctl is None or ctl["mode"] != "match":
            self.stop_shake()
            self.volume()
        if ctl is None:
            self.reset()
            self.status = "off"
            return
        song = player()
        uri = song.get("uri", "")
        if song["state"] != "playing" or not URI.fullmatch(uri):
            self.volume()
            self.reset()
            self.status = {"closed":"open Spotify", "paused":"paused", "stopped":"stopped"}.get(
                song["state"], "waiting for a track")
            return
        if self.db is None:
            self.db = open_library(self.directory)
        now, position = time.monotonic(), song["position"]
        elapsed = now - self.last_tick
        changed = uri != self.uri
        if changed or abs(position - self.position - elapsed) > 4:
            self.stop_probe()
            if self.shake is not None:
                try:
                    self.shake.stdin.write(bytes([255]))  # discard the previous passage's transients
                except BrokenPipeError:
                    self.stop_shake()
            if changed:
                self.recent = ([uri] + [u for u in self.recent if u != uri])[:4]
            self.uri, self.since, self.retry, self.detail = uri, now, 0, ""
            self.previous_input = None
            with self.db:
                self.db.execute("""INSERT INTO tracks(uri,title,artist) VALUES(?,?,?)
                    ON CONFLICT(uri) DO UPDATE SET title=excluded.title,artist=excluded.artist""",
                                (uri, song["title"], song["artist"]))
        self.position, self.last_tick = position, now
        if self.previous_input:
            seconds = ctl["at"] - self.previous_input["at"]
            keys = ctl["keys"] - self.previous_input["keys"]
            if 0 < seconds <= 8 and keys >= 0:
                weight = 1 - 0.5 ** (seconds / 6)
                self.rate += weight * (min(25, keys / seconds) - self.rate)
                if self.probe is not None:
                    self.probe_keys += keys
                    self.probe_seconds += seconds
                if keys:
                    with self.db:
                        self.db.execute("UPDATE tracks SET keys=keys+?, seconds=seconds+? WHERE uri=?",
                                        (keys, seconds, uri))
        self.previous_input = ctl
        segment = self.db.execute("""SELECT bpm FROM segments WHERE uri=?
            AND start<=? AND end>? ORDER BY start DESC LIMIT 1""", (uri, position, position)).fetchone()
        remaining = song["duration"] - position
        if self.probe is not None or segment is None:
            self.measure(now, position, remaining)
        label = "%d BPM" % segment[0] if segment else self.detail or "listening"
        self.status = label + " · " + song["title"]
        if ctl["mode"] == "match":
            self.volume(song["volume"])
            bpm = segment[0] if segment else self.db.execute(
                "SELECT bpm FROM tracks WHERE uri=?", (uri,)).fetchone()[0]
            self.update_shake(now, bpm or 0)
        if ctl["mode"] == "match" and now - self.since >= 12 and 0 < remaining <= 4 and self.rate >= 1:
            candidate = choose(self.db, uri, self.rate, self.recent)
            latest = control(self.path)
            if candidate and latest and latest["mode"] == "match":
                player(uri, candidate[0], str(candidate[1]))
                self.since = now

    def run(self):
        try:
            while not self.stopping.is_set():
                try:
                    self.tick()
                except (OSError, RuntimeError, ValueError, sqlite3.Error, subprocess.SubprocessError) as exc:
                    self.reset()
                    self.status = ("Install Xcode Command Line Tools for BPM capture"
                                   if isinstance(exc, subprocess.CalledProcessError) else str(exc))[:100]
                    self.stopping.wait(4)
                self.stopping.wait(1)
        finally:
            self.stop_shake()
            self.stop_probe()
            if self.db:
                self.db.close()
            self.volume()
