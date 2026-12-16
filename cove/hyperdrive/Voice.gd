# Hyperdrive's voice at home: passive listening through the voice-training
# helper (~/Documents/code/voice-training/cove_voice.py), the same one the Cove's
# voice mode uses, so a take is measured and judged exactly as it is there.
#
# Away from home Hyperdrive's own dictation (ffmpeg + whisper in hyperdrived) is
# used instead. At home, with ⌘D on, there is nothing to hold: a background take
# is always recording, a phrase ends after a short silence, and its judged text
# comes back as `phrase`. A held-Space take in the Cove wins the mic straight
# away (the helper preempts us), and we pick up again after it.
extends Node

signal phrase(r: Dictionary)

const PORT := 47321
const CONFIG := "~/.config/cove/voice.json"
const VOICE_DIR := "~/Documents/code/voice-training"
const CHECK_S := 20.0         # how often to look at which network we're on
const END_SILENCE := 0.9      # this long unvoiced after speech ends a phrase
const MAX_PHRASE := 25.0
const REFRESH_S := 20.0       # a take with no speech is restarted, to stay small
const KEEP_N := 8             # rotating files for the music's samples

var want := false             # ⌘D
var home := false
var cfg := {"mode": "auto", "home_routers": []}
var targets := {"target_f0": 230.0, "pass_f0": 210.0, "target_df": 1150.0, "pass_df": 1110.0}
var pass_rate := 0.0          # recent daily pass rate, from the helper's history
var data_dir := ""
var line_gen: Callable        # Hyperdrive's current line, so a result can't land in a later one

var tcp: StreamPeerTCP = null
var connected := false
var launched_ms := -100000
var rx := ""
var taking := false
var take_t := 0.0
var voiced_at := -1.0
var last_voiced := 0.0
var wait_until := 0.0
var keep_i := 0
var pending := {}             # tag -> {gen, wav}: takes stopped, waiting for their results
var tag_n := 0
var cur_tag := ""
var phrase_gen := -1

# live, smoothed, for the ribbon
var f0 := 0.0
var df := 0.0
var rms := 0.0
var alpha := 0.0
var voiced_now := false
var flash := 0.0
var flash_pass := false
var flash_text := ""

var check_t := 999.0
var check_thread: Thread = null


func setup(dir: String, gen: Callable) -> void:
	data_dir = dir
	line_gen = gen
	DirAccess.make_dir_recursive_absolute(dir + "/voice/takes")
	_load_config()


func _path(p: String) -> String:
	return p.replace("~", OS.get_environment("HOME"))


func _now() -> float:
	return Time.get_ticks_msec() / 1000.0


func _load_config() -> void:
	var f := FileAccess.open(_path(CONFIG), FileAccess.READ)
	if f == null:
		return
	var d = JSON.parse_string(f.get_as_text())
	if typeof(d) == TYPE_DICTIONARY:
		cfg.merge(d, true)


func active() -> bool:  # the Cove's rule: on at home (or forced on), never while paused
	if Time.get_unix_time_from_system() < float(cfg.get("paused_until", 0.0)):
		return false
	match str(cfg.get("mode", "auto")):
		"on": return true
		"off": return false
	return home


func listening() -> bool:
	return want and active() and connected


func _exit_tree() -> void:
	if check_thread:
		check_thread.wait_to_finish()
	_drop()


# --- network: the same router check as the Cove ------------------------------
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
		if "no entry" in (str(out[0]) if out.size() > 0 else ""):
			# the ARP cache forgot the router: one ping brings it back
			OS.execute("/sbin/ping", ["-c", "1", "-t", "1", gw], [])
			out = []
			OS.execute("/usr/sbin/arp", ["-n", gw], out)
		var words := (str(out[0]) if out.size() > 0 else "").split(" ", false)
		var at := words.find("at")
		if at != -1 and at + 1 < words.size() and words[at + 1].count(":") == 5:
			mac = words[at + 1]
	call_deferred("_on_router", mac)


func _on_router(mac: String) -> void:
	if check_thread != null:
		check_thread.wait_to_finish()
		check_thread = null
	_load_config()
	home = mac != "" and mac in cfg.get("home_routers", [])


# --- the helper connection -----------------------------------------------------
func _send(obj: Dictionary) -> void:
	if tcp != null and connected:
		tcp.put_data((JSON.stringify(obj) + "\n").to_utf8_buffer())


func _ensure() -> void:
	if tcp == null:
		tcp = StreamPeerTCP.new()
		tcp.connect_to_host("127.0.0.1", PORT)
	tcp.poll()
	var st := tcp.get_status()
	if st == StreamPeerTCP.STATUS_CONNECTED:
		connected = true
		return
	connected = false
	if st == StreamPeerTCP.STATUS_CONNECTING:
		return
	tcp = null
	taking = false
	if Time.get_ticks_msec() - launched_ms > 15000:  # not running: start it, as the Cove does
		launched_ms = Time.get_ticks_msec()
		var ps := []
		OS.execute("/usr/bin/pgrep", ["-f", "cove_voice.py"], ps)
		if str(ps[0] if ps.size() > 0 else "").strip_edges() != "":
			return  # it's still loading its models: don't start a second one
		OS.create_process("/bin/sh", ["-c",
			"cd \"%s\" && exec \"$HOME/.local/bin/uv\" run cove_voice.py >>/tmp/cove-voice.log 2>&1" % _path(VOICE_DIR)])


func _drop() -> void:
	if connected:
		_send({"cmd": "cancel"})
		_send({"cmd": "quit"})  # the helper only exits if the Cove isn't connected
	tcp = null
	connected = false
	taking = false
	pending.clear()


func _pump() -> void:
	var n := tcp.get_available_bytes()
	if n <= 0:
		return
	var got = tcp.get_data(n)
	if got[0] != OK:
		return
	rx += (got[1] as PackedByteArray).get_string_from_utf8()
	while rx.contains("\n"):
		var i := rx.find("\n")
		var line := rx.substr(0, i)
		rx = rx.substr(i + 1)
		var m = JSON.parse_string(line)
		if typeof(m) == TYPE_DICTIONARY:
			_on_event(m)


func _on_event(m: Dictionary) -> void:
	var now := _now()
	match str(m.get("ev", "")):
		"level":
			if not taking:
				return
			var hz := float(m.get("f0", 0.0))
			var r := float(m.get("rms", 0.0))
			voiced_now = hz > 0.0 and r > 0.004
			# one-pole smoothing on the 50 ms updates: rises faster than it falls
			rms = lerp(rms, r, 0.6 if r > rms else 0.2)
			if voiced_now:
				f0 = hz if f0 <= 0.0 else lerp(f0, hz, 0.4 if hz > f0 else 0.18)
				last_voiced = now
				if voiced_at < 0.0:
					voiced_at = now
					phrase_gen = int(line_gen.call()) if line_gen.is_valid() else 0
			if m.has("dF"):
				var d := float(m.dF)
				df = d if df <= 0.0 else lerp(df, d, 0.3)
		"result":
			var tg := str(m.get("tag", ""))
			var p: Dictionary = pending.get(tg, {})
			pending.erase(tg)
			if tg == "" or not tg.begins_with("hd-"):
				return  # not one of ours
			if bool(m.get("empty", false)) or str(m.get("text", "")).strip_edges() == "":
				return
			var hz := float(m.get("f0", 0.0) if m.get("f0") != null else 0.0)
			var d = m.get("dF")
			var ok := bool(m.get("pass", false))
			var near := not ok and hz >= float(targets.pass_f0) - 10.0 \
				and (d == null or float(d) >= float(targets.pass_df) - 40.0)
			flash = 1.5
			flash_pass = ok
			flash_text = ("✓ %d Hz" % int(hz)) if ok else ("%d / %d Hz" % [int(hz), int(targets.pass_f0)])
			phrase.emit({"text": str(m.text).strip_edges(), "pass": ok, "near": near, "f0": hz,
				"dF": d, "reasons": m.get("reasons", []), "wav": p.get("wav", ""), "gen": int(p.get("gen", -1))})
		"preempted", "busy":  # the Cove has the mic (a held-Space take): wait, then pick up again
			taking = false
			voiced_at = -1.0
			wait_until = now + 2.5
		"config":
			for k in targets:
				if m.has(k):
					targets[k] = float(m[k])
		"history":
			var days: Array = m.get("days", [])
			var rates: Array = []
			for dd in days.slice(max(0, days.size() - 14)):
				if dd.get("passRate") != null:
					rates.append(float(dd.passRate))
			pass_rate = 0.0 if rates.is_empty() else rates.reduce(func(a, b): return a + b) / rates.size()


func _start_take() -> void:
	keep_i = (keep_i + 1) % KEEP_N
	var wav := data_dir + "/voice/takes/take-%d.wav" % keep_i
	tag_n += 1
	cur_tag = "hd-%d" % tag_n
	_send({"cmd": "start", "passive": true, "keep": wav, "tag": cur_tag})
	taking = true
	take_t = _now()
	voiced_at = -1.0
	phrase_gen = -1
	set_meta("wav", wav)


func _process(dt: float) -> void:
	flash = max(0.0, flash - dt)
	var now := _now()
	check_t += dt
	if check_t > CHECK_S and check_thread == null:
		check_t = 0.0
		check_thread = Thread.new()
		check_thread.start(_check_network)
	var on := want and active()
	alpha = lerp(alpha, 1.0 if (on and connected and now - last_voiced < 0.3) else 0.0, 1.0 - exp(-dt / 0.3))
	if not on:
		if tcp != null:
			_drop()
		return
	_ensure()
	if not connected:
		return
	_pump()
	if not taking:
		if now >= wait_until:
			_start_take()
		return
	if voiced_at >= 0.0 and (now - last_voiced > END_SILENCE or now - voiced_at > MAX_PHRASE):
		# the phrase is over: judge it, and keep listening straight away
		_send({"cmd": "stop", "tag": cur_tag})
		pending[cur_tag] = {"gen": phrase_gen, "wav": str(get_meta("wav", ""))}
		taking = false
	elif voiced_at < 0.0 and now - take_t > REFRESH_S:
		_send({"cmd": "cancel"})
		taking = false
