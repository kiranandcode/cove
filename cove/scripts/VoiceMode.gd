extends CanvasLayer
# Voice mode, for voice training: at home, agents only take speech.
#
# While it's on, a focused agent termling (claude/codex/opencode) ignores typed
# text. Hold Space to talk; voice-training/cove_voice.py records the take,
# measures pitch (F0) and resonance (dF), and transcribes it with whisper. A take
# that reaches the targets is pasted into the agent's prompt (Enter sends it); one
# that doesn't shows why, and you hold Space again to retry. Keys that aren't
# text still work: Enter, Esc, Tab, Backspace, arrows, digits (permission menus),
# Ctrl+key and Cmd+V paste. Shells and other termlings are never affected.
#
# It's on when the default router's MAC is in ~/.config/cove/voice.json's
# "home_routers" (macOS hides the Wi-Fi name from apps), or "mode" is "on".
#   Ctrl+Cmd+V        pause for 30 min (an emergency), or resume
#   Ctrl+Cmd+Shift+V  mark / unmark this network as home

const PORT := 47321
const CONFIG := "~/.config/cove/voice.json"
const VOICE_DIR := "~/Documents/code/voice-training"
const PAUSE_S := 30 * 60
const CHECK_S := 20.0
const TRACE_N := 120          # 6 s of 50 ms pitch points
const AGENTS := ["claude", "codex", "opencode"]

var type_text: Callable       # (pane:int, bytes:PackedByteArray), set by Cove

var _cfg := {"mode": "auto", "home_routers": []}
var _router := ""
var _home := false
var _paused_until := 0.0
var _check_t := 0.0
var _check_thread: Thread = null

var _tcp: StreamPeerTCP = null
var _rx := ""
var _launched_ms := -100000
var _connected := false

var _recording := false
var _rec_pane := 0
var _busy := false            # waiting for a take's result
var _trace: Array = []        # live F0 points (0 = unvoiced)
var _dtrace: Array = []       # live dF, same clock (0 = none yet)
var _rms := 0.0
var _history := {}
var _last := {}               # last measured take, for the quality card
var _result := {}
var _result_ms := 0
var _nag_ms := 0
var _stats := {}
var _targets := {"target_f0": 230.0, "pass_f0": 210.0, "target_df": 1150.0, "pass_df": 1110.0}

var _hud: Control


func _ready() -> void:
	layer = 90
	_hud = Control.new()
	_hud.set_anchors_preset(Control.PRESET_FULL_RECT)
	_hud.mouse_filter = Control.MOUSE_FILTER_IGNORE
	_hud.draw.connect(_draw_hud)
	add_child(_hud)
	_load_config()
	_check_t = CHECK_S   # check the network on the first frame


func _exit_tree() -> void:
	if _check_thread != null:
		_check_thread.wait_to_finish()


# --- state -------------------------------------------------------------------

func active() -> bool:
	if Time.get_unix_time_from_system() < _paused_until:
		return false
	match str(_cfg.get("mode", "auto")):
		"on": return true
		"off": return false
	return _home


func _path(p: String) -> String:
	return p.replace("~", OS.get_environment("HOME"))


func _load_config() -> void:
	var f := FileAccess.open(_path(CONFIG), FileAccess.READ)
	if f == null:
		return
	var d = JSON.parse_string(f.get_as_text())
	if typeof(d) == TYPE_DICTIONARY:
		_cfg.merge(d, true)
		_paused_until = float(_cfg.get("paused_until", 0.0))   # a pause survives a Cove reload


func _save_config() -> void:
	DirAccess.make_dir_recursive_absolute(_path("~/.config/cove"))
	var f := FileAccess.open(_path(CONFIG), FileAccess.WRITE)
	if f != null:
		f.store_string(JSON.stringify(_cfg, "  "))


# The default router's MAC, off the main thread (route + arp take a few ms).
func _check_network() -> void:
	var mac := ""
	var out := []
	OS.execute("/sbin/route", ["-n", "get", "default"], out)
	var gw := ""
	for line in (str(out[0]) if out.size() > 0 else "").split("\n"):
		if line.strip_edges().begins_with("gateway:"):
			gw = line.split(":", true, 1)[1].strip_edges()
	if gw != "":
		out = []
		OS.execute("/usr/sbin/arp", ["-n", gw], out)
		# "? (192.168.0.1) at 98:ba:5f:ba:e1:e0 on en0 ifscope [ethernet]"
		var words := (str(out[0]) if out.size() > 0 else "").split(" ", false)
		var at := words.find("at")
		if at != -1 and at + 1 < words.size() and words[at + 1].count(":") == 5:
			mac = words[at + 1]
	call_deferred("_on_router", mac)


func _on_router(mac: String) -> void:
	if _check_thread != null:
		_check_thread.wait_to_finish()
		_check_thread = null
	_router = mac
	_load_config()
	_home = mac != "" and mac in _cfg.get("home_routers", [])


# --- keys ----------------------------------------------------------------------

# Ctrl+Cmd+V / Ctrl+Cmd+Shift+V, from Cove._input. True when consumed.
func chord(event: InputEventKey) -> bool:
	if not (event.keycode == KEY_V and event.ctrl_pressed and event.meta_pressed):
		return false
	if event.shift_pressed:
		var homes: Array = _cfg.get("home_routers", [])
		if _router == "":
			_flash("no network to mark")
		elif _router in homes:
			homes.erase(_router)
			_flash("this network is no longer home")
		else:
			homes.append(_router)
			_flash("this network is home: voice mode on")
		_cfg["home_routers"] = homes
		_save_config()
		_home = _router in homes
	elif _paused_until > Time.get_unix_time_from_system():
		_paused_until = 0.0
		_cfg["paused_until"] = 0.0
		_save_config()
		_flash("voice mode resumed")
	elif active():
		_paused_until = Time.get_unix_time_from_system() + PAUSE_S
		_cfg["paused_until"] = _paused_until
		_save_config()
		_cancel()
		_flash("voice mode paused for 30 min (Ctrl+Cmd+V resumes)")
	else:
		_flash("voice mode is off here (Ctrl+Cmd+Shift+V marks this network as home)")
	return true


# A key for the focused terminal (pane, agent). True when voice mode took it.
func handle_key(event: InputEventKey, pane: int, agent: String) -> bool:
	if event.keycode == KEY_SPACE and not event.pressed and _recording:
		_stop()
		return true
	if not active() or pane == 0 or not (agent in AGENTS):
		return false
	if not event.pressed:
		return event.keycode == KEY_SPACE
	if event.keycode == KEY_SPACE and not (event.ctrl_pressed or event.meta_pressed or event.alt_pressed):
		if not event.echo and not _recording:
			_start(pane)
		return true
	if _allowed(event):
		return false
	_nag_ms = Time.get_ticks_msec()
	_hud.queue_redraw()
	return true


func _allowed(event: InputEventKey) -> bool:
	if event.ctrl_pressed or event.meta_pressed:
		return true
	if event.keycode in [KEY_ENTER, KEY_KP_ENTER, KEY_ESCAPE, KEY_TAB, KEY_BACKSPACE, KEY_DELETE,
			KEY_UP, KEY_DOWN, KEY_LEFT, KEY_RIGHT, KEY_HOME, KEY_END, KEY_PAGEUP, KEY_PAGEDOWN]:
		return true
	return event.unicode >= 0x30 and event.unicode <= 0x39   # digits pick menu options


# --- the voice helper ----------------------------------------------------------

func _send(obj: Dictionary) -> void:
	if _connected:
		_tcp.put_data((JSON.stringify(obj) + "\n").to_utf8_buffer())


func _start(pane: int) -> void:
	if not _connected:
		_flash("voice helper starting… (log: /tmp/cove-voice.log)")
		return
	_recording = true
	_rec_pane = pane
	_trace.clear()
	_dtrace.clear()
	_rms = 0.0
	_result = {}
	_send({"cmd": "start"})


func _stop() -> void:
	_recording = false
	_busy = true
	_send({"cmd": "stop"})


func _cancel() -> void:
	if _recording:
		_send({"cmd": "cancel"})
	_recording = false


func _ensure_helper() -> void:
	if _tcp == null:
		_tcp = StreamPeerTCP.new()
		_tcp.connect_to_host("127.0.0.1", PORT)
	_tcp.poll()
	var st := _tcp.get_status()
	if st == StreamPeerTCP.STATUS_CONNECTED:
		if not _connected:
			_connected = true
			print("cove: voice helper connected")
		return
	_connected = false
	if st == StreamPeerTCP.STATUS_CONNECTING:
		return
	# Not running (or it died): launch it, at most every 15 s while it loads.
	_tcp = null
	if Time.get_ticks_msec() - _launched_ms > 15000:
		_launched_ms = Time.get_ticks_msec()
		OS.create_process("/bin/sh", ["-c",
			"cd \"%s\" && exec \"$HOME/.local/bin/uv\" run cove_voice.py >>/tmp/cove-voice.log 2>&1" % _path(VOICE_DIR)])


func _drop_helper() -> void:
	if _connected:
		_send({"cmd": "quit"})   # uploads and frees the microphone
	_tcp = null
	_connected = false
	_recording = false
	_busy = false


func _pump() -> void:
	var n := _tcp.get_available_bytes()
	if n <= 0:
		return
	var got = _tcp.get_data(n)
	if got[0] != OK:
		return
	_rx += (got[1] as PackedByteArray).get_string_from_utf8()
	while _rx.contains("\n"):
		var i := _rx.find("\n")
		var line := _rx.substr(0, i)
		_rx = _rx.substr(i + 1)
		var m = JSON.parse_string(line)
		if typeof(m) == TYPE_DICTIONARY:
			_on_event(m)


func _on_event(m: Dictionary) -> void:
	match str(m.get("ev", "")):
		"level":
			if _recording:
				_rms = float(m.get("rms", 0.0))
				_trace.append(float(m.get("f0", 0.0)))
				var last_df: float = _dtrace.back() if not _dtrace.is_empty() else 0.0
				_dtrace.append(float(m.get("dF", last_df)) if float(m.get("f0", 0.0)) > 0 else 0.0)
				if _trace.size() > TRACE_N:
					_trace.pop_front()
					_dtrace.pop_front()
		"result":
			_busy = false
			_result = m
			_result_ms = Time.get_ticks_msec()
			if not m.get("empty", false):
				_last = m   # the quality card keeps the last real take
			var text := str(m.get("text", "")).strip_edges()
			if bool(m.get("pass", false)) and text != "" and type_text.is_valid():
				# Bracketed paste, so a leading "!" or "/" is text, not a mode switch.
				var b := (String.chr(27) + "[200~" + text + " " + String.chr(27) + "[201~").to_utf8_buffer()
				type_text.call(_rec_pane, b)
		"stats":
			_stats = m
		"history":
			_history = m
		"config":
			for k in ["target_f0", "pass_f0", "target_df", "pass_df"]:
				if m.has(k):
					_targets[k] = m[k]


func _process(delta: float) -> void:
	_check_t += delta
	if _check_t >= CHECK_S and _check_thread == null:
		_check_t = 0.0
		_check_thread = Thread.new()
		_check_thread.start(_check_network)
	if active():
		_ensure_helper()
		if _connected:
			_pump()
	elif _tcp != null:
		_drop_helper()
	visible = active() or Time.get_ticks_msec() - _nag_ms < 3000
	_hud.queue_redraw()


# --- HUD -----------------------------------------------------------------------
# Colours and axes follow the dashboard's voice tab (TimeChart): pitch on a log
# axis (140–320 Hz here), dF on its own panel, target lines in green.

const BG := Color(0.1, 0.06, 0.12, 0.88)
const PINK := Color(1.0, 0.55, 0.8)
const GREEN := Color(0.45, 0.9, 0.55)
const RED := Color(1.0, 0.4, 0.38)
const AMBER := Color(1.0, 0.75, 0.3)
const DIM := Color(1, 1, 1, 0.55)
const P_LO := 140.0
const P_HI := 320.0

var _flash_text := ""
var _flash_ms := 0


func _flash(s: String) -> void:
	_flash_text = s
	_flash_ms = Time.get_ticks_msec()
	_nag_ms = _flash_ms   # keep the HUD visible while it shows
	print("cove: voice: ", s)


func _y_pitch(r: Rect2, hz: float) -> float:
	var t := clampf(log(hz / P_LO) / log(P_HI / P_LO), 0, 1)
	return r.end.y - t * r.size.y


func _y_lin(r: Rect2, v: float, lo: float, hi: float) -> float:
	return r.end.y - clampf((v - lo) / (hi - lo), 0, 1) * r.size.y


func _hline(r: Rect2, y: float, c: Color) -> void:
	_hud.draw_line(Vector2(r.position.x, y), Vector2(r.end.x, y), c, 1)


func _draw_hud() -> void:
	var font := ThemeDB.fallback_font
	var vp := _hud.size   # Cove scales its UI (content scale), so not the viewport's pixel size
	var now := Time.get_ticks_msec()
	var pulse := 0.5 + 0.5 * sin(now / 180.0)

	# After a take: the frame flashes red three times on a fail, green once on a pass.
	var since := now - _result_ms
	if not _result.is_empty() and not _recording and not _busy and since < 1500:
		var ok := bool(_result.get("pass", false))
		if ok and since < 500:
			_hud.draw_rect(Rect2(Vector2.ZERO, vp).grow(-4), Color(GREEN, 0.8 * (1.0 - since / 500.0)), false, 8)
		elif not ok and int(since / 250) % 2 == 0:
			_hud.draw_rect(Rect2(Vector2.ZERO, vp).grow(-5), Color(RED, 0.9), false, 10)
	# Listening: a pulsing red frame round the whole window; amber while judging.
	if _recording or _busy:
		var c := Color(RED, 0.45 + 0.45 * pulse) if _recording else Color(AMBER, 0.6)
		var wdt := 3.0 + (4.0 * minf(_rms * 25.0, 1.0) if _recording else 0.0)
		_hud.draw_rect(Rect2(Vector2.ZERO, vp).grow(-wdt / 2), c, false, wdt)

	# Top-right pill: mode and today's numbers.
	var pill := "voice mode"
	if _recording:
		pill = "listening… let go of Space to send"
	elif _busy:
		pill = "measuring + transcribing…"
	elif not _connected and active():
		pill += " · starting helper…"
	elif not _stats.is_empty() and int(_stats.get("takes", 0)) > 0:
		pill += " · today %d/%d passed" % [int(_stats.get("passed", 0)), int(_stats.get("takes", 0))]
		if _stats.get("f0") != null:
			pill += " · median %d Hz" % int(_stats.get("f0"))
	if not active():
		pill = "voice mode paused · %d min left" % ceili((_paused_until - Time.get_unix_time_from_system()) / 60.0) \
			if _paused_until > Time.get_unix_time_from_system() else "voice mode off"
	var pw := font.get_string_size(pill, HORIZONTAL_ALIGNMENT_LEFT, -1, 14).x + 28
	if _recording:
		pw += 56
	var pr := Rect2(vp.x - pw - 16, 12, pw, 26)
	_hud.draw_rect(pr, Color(0.35, 0.05, 0.08, 0.92) if _recording else BG)
	var dot := RED if _recording else (AMBER if _busy else PINK)
	_hud.draw_circle(pr.position + Vector2(12, 13), 4.0 + (2.0 * pulse if _recording else 0.0), dot)
	_hud.draw_string(font, pr.position + Vector2(22, 18), pill, HORIZONTAL_ALIGNMENT_LEFT, -1, 14, Color.WHITE)
	if _recording:   # input level meter
		var m := Rect2(pr.end.x - 60, pr.position.y + 9, 48, 8)
		_hud.draw_rect(m, Color(1, 1, 1, 0.15))
		_hud.draw_rect(Rect2(m.position, Vector2(m.size.x * minf(_rms * 25.0, 1.0), m.size.y)), GREEN)

	var below := pr.end.y + 8
	if active() and not _last.is_empty():
		_draw_quality(Rect2(vp.x - 236, below, 220, 96), font)
		below += 104
	if active() and not _history.is_empty():
		_draw_history(Rect2(vp.x - 236, below, 220, 150), font)

	# Bottom panel: live pitch + dF while talking, then the verdict.
	var show_result := not _result.is_empty() \
		and now - _result_ms < (9000 if bool(_result.get("pass", false)) else 15000)
	var lines: Array = []   # [text, colour]
	if now - _flash_ms < 3500 and _flash_text != "":
		lines.append([_flash_text, PINK])
	elif now - _nag_ms < 2000 and not _recording:
		lines.append(["voice mode: hold Space and talk (Ctrl+Cmd+V pauses)", PINK])
	if not (_recording or _busy or show_result or not lines.is_empty()):
		return
	var w := minf(640.0, vp.x - 32)
	var h := 196.0 if (_recording or _busy) else 30.0 + 22.0 * (lines.size() + (4 if show_result else 0))
	var r := Rect2((vp.x - w) / 2, vp.y - h - 24, w, h)
	_hud.draw_rect(r, BG)
	var y := r.position.y + 24
	for l in lines:
		_hud.draw_string(font, Vector2(r.position.x + 14, y), l[0], HORIZONTAL_ALIGNMENT_LEFT, w - 28, 15, l[1])
		y += 22
	if _recording or _busy:
		var inner := Rect2(r.position.x + 44, y - 12, w - 58, r.end.y - y - 2)
		_draw_live(inner, font)
		return
	if show_result:
		var ok := bool(_result.get("pass", false))
		var nums := ""
		if _result.get("f0") != null:
			nums = "%d Hz" % int(_result.get("f0"))
		if _result.get("dF") != null:
			nums += " · dF %d" % int(_result.get("dF"))
		var head := ("✓ passed  " + nums + "  · in the prompt, Enter sends") if ok \
			else ("✗ " + ", ".join(PackedStringArray(_result.get("reasons", []))) + "  · hold Space to retry")
		_hud.draw_string(font, Vector2(r.position.x + 14, y), head, HORIZONTAL_ALIGNMENT_LEFT, w - 28, 15,
			GREEN if ok else RED)
		var text := str(_result.get("text", ""))
		if text != "":
			_hud.draw_multiline_string(font, Vector2(r.position.x + 14, y + 22), "“" + text + "”",
				HORIZONTAL_ALIGNMENT_LEFT, w - 28, 14, 2, Color.WHITE if ok else DIM)
		_draw_onset_words(Vector2(r.position.x + 14, r.end.y - 10), w - 28, font)


# Two stacked panels on one clock, like the dashboard's TimeChart: the pitch
# contour (log axis) and formant spacing dF, each with its pass and target lines.
func _draw_live(r: Rect2, font: Font) -> void:
	var gap := 10.0
	var hp := (r.size.y - gap) * 0.62
	var rp := Rect2(r.position, Vector2(r.size.x, hp))
	var rd := Rect2(r.position + Vector2(0, hp + gap), Vector2(r.size.x, r.size.y - hp - gap))
	var pf := float(_targets.pass_f0)
	var tf := float(_targets.target_f0)
	var pd := float(_targets.pass_df)
	var td := float(_targets.target_df)
	var d_lo := pd - 120.0
	var d_hi := td + 80.0
	for hz in [150.0, 200.0, 250.0, 300.0]:
		_hline(rp, _y_pitch(rp, hz), Color(1, 1, 1, 0.07))
		_hud.draw_string(font, Vector2(rp.position.x - 30, _y_pitch(rp, hz) + 4), str(int(hz)),
			HORIZONTAL_ALIGNMENT_LEFT, -1, 10, DIM)
	_hline(rp, _y_pitch(rp, pf), Color(1, 1, 1, 0.3))
	_hline(rp, _y_pitch(rp, tf), Color(GREEN, 0.6))
	_hline(rd, _y_lin(rd, pd, d_lo, d_hi), Color(1, 1, 1, 0.3))
	_hline(rd, _y_lin(rd, td, d_lo, d_hi), Color(GREEN, 0.6))
	_hud.draw_string(font, Vector2(rd.position.x - 30, rd.position.y + 10), "dF", HORIZONTAL_ALIGNMENT_LEFT, -1, 10, DIM)
	_hud.draw_string(font, Vector2(rd.position.x - 30, _y_lin(rd, td, d_lo, d_hi) + 4), str(int(td)),
		HORIZONTAL_ALIGNMENT_LEFT, -1, 10, GREEN)
	var step := r.size.x / float(TRACE_N - 1)
	var prev := Vector2.INF
	var dprev := Vector2.INF
	for i in _trace.size():
		var f: float = _trace[i]
		var d: float = _dtrace[i] if i < _dtrace.size() else 0.0
		var x := r.position.x + i * step
		if f > 0:
			var p := Vector2(x, _y_pitch(rp, f))
			if prev != Vector2.INF:
				_hud.draw_line(prev, p, GREEN if f >= pf else PINK, 3, true)
			prev = p
		else:
			prev = Vector2.INF
		if d > 0:
			var q := Vector2(x, _y_lin(rd, d, d_lo, d_hi))
			if dprev != Vector2.INF:
				_hud.draw_line(dprev, q, GREEN if d >= pd else PINK, 2, true)
			dprev = q
		else:
			dprev = Vector2.INF
	var last := 0.0
	for i in range(_trace.size() - 1, -1, -1):
		if _trace[i] > 0:
			last = _trace[i]
			break
	var lastd: float = _dtrace.back() if not _dtrace.is_empty() else 0.0
	var lbl := "%d Hz" % int(last) if last > 0 else "—"
	if lastd > 0:
		lbl += "  ·  dF %d" % int(lastd)
	_hud.draw_string(font, Vector2(r.end.x - 150, r.position.y + 4), lbl, HORIZONTAL_ALIGNMENT_RIGHT, 150, 13,
		Color.WHITE if _recording else DIM)


# The quiet corner panel: recent takes (pitch, dF; dots green = passed) and
# the last two weeks' daily medians with pass rate.
func _draw_history(r: Rect2, font: Font) -> void:
	_hud.draw_rect(r, Color(0.1, 0.06, 0.12, 0.55))
	var takes: Array = _history.get("takes", [])
	var days: Array = _history.get("days", [])
	var a := 0.75
	var pad := 8.0
	var rw := r.size.x - 2 * pad
	var row := (r.size.y - 2 * pad) / 3.0   # a 12 px label over each plot
	var rows := []
	for i in 3:
		rows.append(Rect2(r.position.x + pad, r.position.y + pad + 14 + i * row, rw, row - 20))
	var labels := ["pitch, last %d takes" % takes.size(), "dF, last %d takes" % takes.size(),
		"daily median pitch · pass rate"]
	for i in 3:
		_hud.draw_string(font, rows[i].position + Vector2(0, -4), labels[i], HORIZONTAL_ALIGNMENT_LEFT, -1, 9, Color(1, 1, 1, 0.45))
	var pf := float(_targets.pass_f0)
	var pd := float(_targets.pass_df)
	var td := float(_targets.target_df)
	_hline(rows[0], _y_pitch(rows[0], float(_targets.target_f0)), Color(GREEN, 0.35))
	_hline(rows[1], _y_lin(rows[1], td, pd - 120, td + 80), Color(GREEN, 0.35))
	var n := maxi(takes.size(), 2)
	for i in takes.size():
		var t: Dictionary = takes[i]
		var x: float = rows[0].position.x + rw * i / float(n - 1)
		var c := Color(GREEN if t.get("pass", false) else PINK, a)
		if t.get("f0") != null:
			_hud.draw_circle(Vector2(x, _y_pitch(rows[0], float(t.f0))), 2.0, c)
		if t.get("dF") != null:
			_hud.draw_circle(Vector2(x, _y_lin(rows[1], float(t.dF), pd - 120, td + 80)), 2.0, c)
	var dn := maxi(days.size(), 2)
	var prev := Vector2.INF
	for i in days.size():
		var d: Dictionary = days[i]
		var x: float = rows[2].position.x + rw * i / float(dn - 1)
		var bh: float = rows[2].size.y * float(d.get("passRate", 0.0))
		_hud.draw_rect(Rect2(x - 3, rows[2].end.y - bh, 6, bh), Color(GREEN, 0.25))
		if d.get("f0") != null:
			var p := Vector2(x, _y_pitch(rows[2], float(d.f0)))
			if prev != Vector2.INF:
				_hud.draw_line(prev, p, Color(PINK, a), 1.5, true)
			_hud.draw_circle(p, 2.0, Color(PINK, a))
			prev = p


# Onsets on the last take's vowel-initial words: hard ones red, breathy amber,
# balanced or linked green ("onsets: eight ✗  every ✓").
func _draw_onset_words(at: Vector2, w: float, font: Font) -> void:
	var ons: Array = _result.get("onsets", [])
	if ons.is_empty():
		return
	var x := at.x
	_hud.draw_string(font, Vector2(x, at.y), "onsets:", HORIZONTAL_ALIGNMENT_LEFT, -1, 13, DIM)
	x += 52
	for o in ons:
		var kind := str(o.get("kind", ""))
		var c: Color = RED if kind == "hard" else (AMBER if kind == "breathy" else GREEN)
		var mark := " ✗" if kind == "hard" else (" ~" if kind == "breathy" else " ✓")
		var word := str(o.get("word", "")).trim_suffix(".").trim_suffix(",").trim_suffix("?") + mark
		var ww := font.get_string_size(word, HORIZONTAL_ALIGNMENT_LEFT, -1, 13).x
		if x + ww > at.x + w:
			break
		_hud.draw_string(font, Vector2(x, at.y), word, HORIZONTAL_ALIGNMENT_LEFT, -1, 13, c)
		x += ww + 12


const DRILLS := {
	"onsets": ["onsets", "start vowel words easy: not clicky, not breathy (eight, I, every)"],
	"sharpness": ["sharpness", "small sharp vowels, uh → eh, whole word (about, again)"],
}


# The last take's voice quality as bars, with today's drill on top. Each bar
# runs from your everyday voice to the target; the tick is the pass mark.
func _draw_quality(r: Rect2, font: Font) -> void:
	var ok := bool(_last.get("pass", false))
	_hud.draw_rect(r, Color(0.1, 0.06, 0.12, 0.7))
	_hud.draw_rect(Rect2(r.position, Vector2(3, r.size.y)), GREEN if ok else RED)
	var focus := str(_stats.get("focus", _last.get("focus", "")))
	var drill: Array = DRILLS.get(focus, ["", ""])
	var x := r.position.x + 10
	var y := r.position.y + 14
	if drill[0] != "":
		_hud.draw_string(font, Vector2(x, y), "drill: " + drill[0], HORIZONTAL_ALIGNMENT_LEFT, -1, 11, PINK)
		_hud.draw_string(font, Vector2(x, y + 12), drill[1], HORIZONTAL_ALIGNMENT_LEFT, r.size.x - 16, 9, Color(1, 1, 1, 0.5))
	y += 30
	var pf := float(_targets.pass_f0)
	var tf := float(_targets.target_f0)
	var pd := float(_targets.pass_df)
	var td := float(_targets.target_df)
	var bars := []   # [label, value text, fraction, pass fraction, emphasised]
	if _last.get("f0") != null:
		var f := float(_last.f0)
		bars.append(["pitch", "%d Hz" % int(f), inverse_lerp(170.0, tf, f), inverse_lerp(170.0, tf, pf), false])
	if _last.get("dF") != null:
		var d := float(_last.dF)
		bars.append(["resonance", "dF %d" % int(d), inverse_lerp(1060.0, td, d), inverse_lerp(1060.0, td, pd),
			focus == "sharpness"])
	var on := int(_last.get("softOnsets", 0)) + int(_last.get("hardOnsets", 0)) + int(_last.get("breathyOnsets", 0))
	if on > 0:
		var soft := int(_last.get("softOnsets", 0))
		bars.append(["easy onsets", "%d/%d" % [soft, on], soft / float(on), -1.0, focus == "onsets"])
	for b in bars:
		var lc := Color.WHITE if b[4] else Color(1, 1, 1, 0.7)
		_hud.draw_string(font, Vector2(x, y + 4), b[0], HORIZONTAL_ALIGNMENT_LEFT, -1, 10, lc)
		var bar := Rect2(x + 78, y - 3, r.size.x - 150, 7)
		_hud.draw_rect(bar, Color(1, 1, 1, 0.12))
		var fr := clampf(float(b[2]), 0.0, 1.0)
		var good: bool = float(b[3]) < 0 and fr >= 0.66 or float(b[3]) >= 0 and float(b[2]) >= float(b[3])
		_hud.draw_rect(Rect2(bar.position, Vector2(bar.size.x * fr, bar.size.y)), Color(GREEN if good else PINK, 0.85))
		if float(b[3]) >= 0:
			var tx: float = bar.position.x + bar.size.x * clampf(float(b[3]), 0, 1)
			_hud.draw_line(Vector2(tx, bar.position.y - 2), Vector2(tx, bar.end.y + 2), Color.WHITE, 1)
		_hud.draw_string(font, Vector2(bar.end.x + 6, y + 4), b[1], HORIZONTAL_ALIGNMENT_LEFT, -1, 10, lc)
		y += 16
