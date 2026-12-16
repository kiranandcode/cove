# Games: a beat lane on the song you're playing, to keep the rhythm up while
# agents work. It only watches keys: nothing here takes a key, changes the line
# or decides where it goes.
#
#   lane   with Spotify playing, flat tabs ride a lane on the song's beats,
#          Guitar Hero style. Where the beats fall comes from the song itself
#          (Hyperdrive's live clock in match mode, beats.sh otherwise), so it is
#          in time from the first tab and your typing never moves it. Any key
#          taps, Tab and Enter included. A missed tab just greys out and the
#          combo halves; extra keys never count against you, so typing plays it.
#   beat   with no song but the built-in music on: each key is judged against
#          the music's 8th notes, a streak on the beat.
#
# ⌘G turns it on or off.
extends Node2D

const MODES := ["on", "off"]
const BEATS := "/tmp/cove/hyperdrive/beats.json"  # spotify_beats.m: the song's beat grid, outside match mode
const LANE_AHEAD := 2.4       # seconds of tabs visible ahead of the hit line
const GROUND := 112.0         # the lane sits this far above the bottom edge (clear of the key row)
const HIT_X := 90.0

var hd: Node                  # Hyperdrive, for fonts, caret and the clocks
var mode := "on"
var t := 0.0
var flashes: Array = []       # {k, t, c}: a tab that was hit, flaring out

var beat_streak := 0
var beat_best := 0
var judge := ""
var judge_t := -10.0
var judge_c := Color.WHITE

var tap_frame := -1

var bpm := 0.0                # the song's; 0 = no lane
var phi := 0.0                # our clock's time of beat 0
var lane_hits := {}           # beat index -> "perfect" | "good" | "ok" | "miss"
var lane_checked := -1        # beats before this are judged
var lane_combo := 0
var lane_score := 0
var lane_best := 0
var lane_last := ""
var lane_last_t := -10.0
var lane_c := Color.WHITE
var lane_audio_clock := false
var beats_launched := -100.0
var beats_tries := 0          # launches without a fresh beats.json: back off
var beats_read_t := -1.0
var beats_d = null            # last beats.json, read 4 times a second
var lane_status := ""         # why there's no lane right now (from beats.sh)


func setup(h: Node, m: String) -> void:
	hd = h
	mode = "off" if m == "off" else "on"
	set_process(mode != "off")


func cycle() -> String:
	mode = "off" if mode == "on" else "on"
	set_process(mode != "off")
	queue_redraw()
	return mode


func _covered() -> bool:
	return bool(hd.get("help_on")) or bool(hd.get("picker_on"))


func key(_ch: String) -> void:
	pass  # typed characters: taps come from tap(), for every key


func tap() -> void:
	# Any key press at all (Hyperdrive calls this for each one). One per frame,
	# so a paste or a key chord is one tap.
	if mode == "off" or Engine.get_process_frames() == tap_frame:
		return
	tap_frame = Engine.get_process_frames()
	if bpm > 0.0:
		_lane_tap()
	else:
		_judge_beat()


func _wall() -> float:
	return Time.get_ticks_usec() / 1e6


func _lane_tap() -> void:
	# It lands on the nearest beat; a beat already hit ignores more keys
	# (typing between beats costs nothing). Taps never move the grid.
	var P := 60.0 / bpm
	var now := _wall()
	var k := roundi((now - phi) / P)
	var err := now - (phi + k * P)
	if absf(err) > 0.4 * P or lane_hits.has(k):
		return
	var a := absf(err)
	var g := "perfect" if a < 0.06 else ("good" if a < 0.11 else "ok")
	lane_hits[k] = g
	lane_combo += 1
	lane_best = max(lane_best, lane_combo)
	lane_score += {"perfect": 30, "good": 20, "ok": 10}[g] * (1 + mini(lane_combo / 8, 3))
	lane_last = g
	lane_last_t = t
	lane_c = {"perfect": Color("#ffd166"), "good": Color("#7ee787"), "ok": Color("#6cb6ff")}[g]
	flashes.append({"t": 0.0, "c": lane_c})


func _lane_y() -> float:
	return get_viewport_rect().size.y - GROUND - 70.0


func _lane_x(when: float) -> float:
	var w := get_viewport_rect().size.x * 0.5 - 60.0
	return HIT_X + (when - _wall()) / LANE_AHEAD * (w - HIT_X)


func _lane_update() -> void:
	var timing: Dictionary = hd.groove()
	var has_clock := timing.has("beats")
	var b := 0.0
	if has_clock:
		var period := 2.0 * float(timing.len)
		var anchor := _wall() - fposmod(float(timing.beats), 1.0) * period
		var index := roundi((anchor - phi) * bpm / 60.0) if bpm > 0 else 0
		phi = anchor - index * period
		b = 60.0 / period
	elif str(hd.get("spotify_mode")) != "off":
		# the song's own beat grid from beats.sh (started here when needed)
		if t - beats_read_t > 0.25:
			beats_read_t = t
			beats_d = JSON.parse_string(FileAccess.get_file_as_string(BEATS)) if FileAccess.file_exists(BEATS) else null
		var d = beats_d
		var fresh: bool = d is Dictionary and Time.get_unix_time_from_system() - float(d.get("at", 0)) < 3.0
		lane_status = str(d.get("status", "")) if fresh else ""
		if fresh:
			beats_tries = 0
		if fresh and float(d.get("bpm", 0)) > 0 and float(d.get("conf", 0)) >= 0.15:
			b = float(d.bpm)
			var P := 60.0 / b
			var beat := float(d.beat) - Time.get_unix_time_from_system() + _wall()  # unix -> our clock
			if b != bpm:
				phi = beat
			else:  # follow the song's grid smoothly
				phi += 0.2 * (fposmod(beat - phi + P / 2.0, P) - P / 2.0)
		elif not fresh:
			var st := str(hd.get("spotify_status"))
			var playing := not (st.begins_with("paused") or st.begins_with("stopped") or st.begins_with("open Spotify") or st == "off")
			if playing and t - beats_launched > 15.0 * pow(2.0, mini(beats_tries, 3)):
				beats_launched = t
				beats_tries += 1
				OS.create_process("/bin/sh", [ProjectSettings.globalize_path("res://beats.sh")])
			lane_status = "starting the beat finder…" if playing else ""
	if (has_clock != lane_audio_clock) or (not has_clock and b != bpm):
		lane_hits.clear()
		lane_checked = -1
	lane_audio_clock = has_clock
	bpm = b
	if bpm <= 0.0:
		return
	var P := 60.0 / bpm
	var now := _wall()
	if lane_checked < 0:
		lane_checked = roundi((now - phi) / P)
	# tabs that passed unhit grey out: the combo halves, nothing else
	while phi + lane_checked * P + 0.4 * P < now:
		if not lane_hits.has(lane_checked):
			lane_hits[lane_checked] = "miss"
			lane_combo = lane_combo / 2
		lane_checked += 1
	if lane_hits.size() > 64:
		for k in lane_hits.keys():
			if k < lane_checked - 16:
				lane_hits.erase(k)


func _tab(x: float, y: float, w: float, h: float, c: Color) -> void:
	# a flat tab with squared-off corners
	draw_rect(Rect2(x - w / 2.0, y - h / 2.0, w, h), c)


func _draw_lane(mono: Font, bold: Font) -> void:
	var y := _lane_y()
	var w := get_viewport_rect().size.x * 0.5 - 60.0
	var P := 60.0 / bpm
	var now := _wall()
	var beat_ph := fposmod(now - phi, P) / P
	var thump := pow(1.0 - min(beat_ph, 1.0 - beat_ph) * 2.0, 4.0)  # strongest on each beat
	draw_rect(Rect2(40, y - 30, w - 40, 60), Color(1, 1, 1, 0.07))
	draw_line(Vector2(40, y - 30), Vector2(w, y - 30), Color(1, 1, 1, 0.16), 1.0)
	draw_line(Vector2(40, y + 30), Vector2(w, y + 30), Color(1, 1, 1, 0.16), 1.0)
	# the hit line: a bar across the lane that brightens on each beat
	draw_rect(Rect2(HIT_X - 3, y - 36, 6, 72), Color(1, 1, 1, 0.45 + 0.45 * thump))
	var k0 := roundi((now - phi) / P) - 2
	var k1 := k0 + int(LANE_AHEAD / P) + 4
	for k in range(k0, k1):
		var x := _lane_x(phi + k * P)
		if x < 40.0 or x > w:
			continue
		var res := str(lane_hits.get(k, ""))
		var big := posmod(k, 4) == 0
		var tw := 22.0 if big else 16.0
		if res == "miss":
			_tab(x, y, tw, 44, Color(1, 1, 1, 0.13))
		elif res == "":
			_tab(x, y, tw, 48, Color("#ff5fa2") if big else Color("#6cb6ff"))
	for f in flashes:  # a hit flares out at the line
		var k: float = 1.0 - float(f.t) / 0.25
		_tab(HIT_X, y, 22.0 + 30.0 * (1.0 - k), 48 + 16 * (1.0 - k), Color(f.c, 0.8 * k))
	if t - lane_last_t < 0.45:
		var k := 1.0 - (t - lane_last_t) / 0.45
		draw_string(bold, Vector2(70, y - 46 - 14 * (1.0 - k)), lane_last.to_upper() if lane_last == "perfect" else lane_last,
			HORIZONTAL_ALIGNMENT_LEFT, -1, 18, Color(lane_c, k))
	var info := "♪ %d bpm  ·  %d  ×%d  ·  best ×%d  ·  any key taps  ·  ⌘G" % [int(bpm), lane_score, lane_combo, lane_best]
	draw_string(mono, Vector2(40, y + 52), info, HORIZONTAL_ALIGNMENT_LEFT, w - 40, 13, Color(1, 1, 1, 0.45))


func _judge_beat() -> void:
	var g: Dictionary = hd.groove()
	if g.is_empty():
		return
	var off: float = min(g.phase, 1.0 - g.phase) * g.len  # seconds from the nearest 8th note
	judge_t = t
	var n8: float = g.len
	if off < 0.1 * n8:   # random typing lands here 20% of the time, "good" 40%
		beat_streak += 1
		judge = "PERFECT"
		judge_c = Color("#ffd166")
	elif off < 0.2 * n8:
		beat_streak += 1
		judge = "good"
		judge_c = Color("#7ee787")
	else:
		beat_streak = 0
		judge = "off"
		judge_c = Color(1, 1, 1, 0.35)
	beat_best = max(beat_best, beat_streak)


func _process(dt: float) -> void:
	t += dt
	if hd == null:
		return
	_lane_update()
	for f in flashes:
		f.t += dt
	flashes = flashes.filter(func(f): return f.t < 0.25)
	queue_redraw()


func _draw() -> void:
	if hd == null or mode == "off" or _covered():
		return
	var s := get_viewport_rect().size
	var mono: Font = hd.get("mono")
	var bold: Font = hd.get("fbold")
	if bpm > 0.0:
		_draw_lane(mono, bold)
		return
	if lane_status != "" and lane_status != "paused":
		draw_string(mono, Vector2(40, _lane_y()), "♪ " + lane_status, HORIZONTAL_ALIGNMENT_LEFT, s.x * 0.5 - 100, 14, Color(1, 1, 1, 0.45))
	if beat_best > 0 and not hd.groove().is_empty():
		draw_string(mono, Vector2(40, s.y - GROUND + 24), "on the beat %d (best %d)   ⌘G" % [beat_streak, beat_best],
			HORIZONTAL_ALIGNMENT_LEFT, -1, 13, Color(1, 1, 1, 0.4))
	if t - judge_t < 0.4 and judge != "off":
		var k := 1.0 - (t - judge_t) / 0.4
		draw_string(bold, hd.get("caret") + Vector2(12, -34), judge, HORIZONTAL_ALIGNMENT_LEFT, -1, 16, Color(judge_c, k))
