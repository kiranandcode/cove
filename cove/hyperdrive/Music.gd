# Hyperdrive's music: typing-driven vertical layering (see music.py for the sound).
#
# Energy picks which 4-bar loops play (they run sample-locked in one
# AudioStreamSynchronized); typing speed opens a low-pass on the Music bus; each
# key plays a pluck from the current chord, quantised to the next 16th; ⏎ is a
# drop (impact now, filter wide open, layers held for 8 bars). It never falls to
# silence: the pad is always there, and idling only fades it down.
extends Node

const BPM := 126.0
const BEAT := 60.0 / BPM
const BAR := BEAT * 4.0
const S16 := BEAT / 4.0
const LOOP := BAR * 4.0
const ON := [0.0, 4.0, 10.0, 16.0, 24.0, 34.0]   # energy at which each layer comes in
const HYST := 3.0                                 # ...and goes out this far below
const GAIN := [-6.0, -5.0, -3.0, -6.0, -7.0, -9.0]
const OFF_DB := -60.0
const CHORD_TONES := [[69, 72, 76, 81, 84, 88], [69, 72, 81, 84], [72, 76, 79, 84, 88, 91], [74, 79, 86, 91]]
const VERSION := "3"

var dir := ""
var ready_ok := false
var enabled := false
var player: AudioStreamPlayer
var sync: AudioStreamSynchronized
var plucks := {}
var impact: AudioStreamWAV
var pool: Array[AudioStreamPlayer] = []
var lpf: AudioEffectLowPassFilter
var bus := -1
var t0 := 0.0               # wall-clock time the loop started
var layer_on: Array[bool] = [true, false, false, false, false, false]
var fades: Array = []       # per layer: {from, to, start, dur} in seconds of wall time
var cutoff := 600.0
var hold_until := 0.0       # afterglow: layers can't drop out before this
var force_until := 0.0      # after ⏎, at least the kick tier
var queued_slot := -1       # the 16th a pluck is already waiting for
var pending_plucks: Array = []
var last_key := 0.0
var render_thread: Thread


func setup(data_dir: String, script_dir: String, on: bool) -> void:
	dir = data_dir
	enabled = on
	for i in 6:
		fades.append({"from": OFF_DB, "to": OFF_DB, "start": 0.0, "dur": 0.0})
	var ver := FileAccess.get_file_as_string(dir + "/version") if FileAccess.file_exists(dir + "/version") else ""
	if ver.strip_edges() == VERSION:
		_load()
	else:  # first run: render the stems (about a second) off the main thread
		render_thread = Thread.new()
		render_thread.start(func(): OS.execute("python3", [script_dir.path_join("music.py"), dir]))


func _now() -> float:
	return Time.get_ticks_msec() / 1000.0


func _load() -> void:
	bus = AudioServer.get_bus_index("Music")
	if bus < 0:
		AudioServer.add_bus()
		bus = AudioServer.bus_count - 1
		AudioServer.set_bus_name(bus, "Music")
		lpf = AudioEffectLowPassFilter.new()
		lpf.cutoff_hz = 600.0
		AudioServer.add_bus_effect(bus, lpf)
		var rev := AudioEffectReverb.new()
		rev.wet = 0.15
		rev.room_size = 0.6
		AudioServer.add_bus_effect(bus, rev)
		AudioServer.add_bus_effect(bus, AudioEffectHardLimiter.new())
	AudioServer.set_bus_volume_db(bus, -12.0)
	sync = AudioStreamSynchronized.new()
	var names := ["0-pad", "1-hats", "2-kick", "3-bass", "4-arp", "5-lead"]
	sync.stream_count = names.size()
	for i in names.size():
		sync.set_sync_stream(i, _wav(names[i], true))
		sync.set_sync_stream_volume(i, GAIN[0] if i == 0 else OFF_DB)
	fades[0] = {"from": GAIN[0], "to": GAIN[0], "start": 0.0, "dur": 0.0}
	for m in [69, 72, 74, 76, 79, 81, 84, 86, 88, 91]:
		plucks[m] = _wav("pluck-%d" % m, false)
	impact = _wav("impact", false)
	player = AudioStreamPlayer.new()
	player.stream = sync
	player.bus = "Music"
	add_child(player)
	for i in 8:
		var p := AudioStreamPlayer.new()
		p.bus = "Music"
		add_child(p)
		pool.append(p)
	ready_ok = true
	if enabled:
		_start()


func _wav(name: String, loop: bool) -> AudioStreamWAV:
	var w := AudioStreamWAV.load_from_file(dir + "/" + name + ".wav")
	if w and loop:
		w.loop_mode = AudioStreamWAV.LOOP_FORWARD
		w.loop_begin = 0
		w.loop_end = int(round(LOOP * w.mix_rate))
	return w


func _start() -> void:
	player.play()
	t0 = _now() + AudioServer.get_output_latency()


func set_enabled(on: bool) -> void:
	enabled = on
	if not ready_ok:
		return
	if on and not player.playing:
		_start()
	elif not on:
		player.stop()


func _clock() -> float:
	return fmod(max(0.0, _now() - t0), LOOP)


func key() -> void:
	last_key = _now()
	if not (ready_ok and enabled):
		return
	var c := _clock()
	var slot := int(ceil(c / S16))
	if slot == queued_slot:
		return  # one pluck per 16th; extra keys just feed the energy
	queued_slot = slot
	var tones: Array = CHORD_TONES[int(c / BAR) % 4]
	var m: int = tones[randi() % tones.size()]
	pending_plucks.append({"at": _now() + (slot * S16 - c), "m": m})


func drop() -> void:
	# ⏎: the impact lands now (not quantised: it is the reply to her key), the
	# filter flies open, and the groove is held for 8 bars.
	last_key = _now()
	if not (ready_ok and enabled):
		return
	_play(impact, 0.0)
	cutoff = 14000.0
	hold_until = _now() + BAR * 8.0
	force_until = _now() + BAR * 4.0


func _play(s: AudioStream, db: float) -> void:
	for p in pool:
		if not p.playing:
			p.stream = s
			p.volume_db = db
			p.play()
			return


func update(energy: float, keys_per_s: int) -> void:
	if render_thread and not render_thread.is_alive():
		render_thread.wait_to_finish()
		render_thread = null
		_load()
	if not (ready_ok and enabled):
		return
	var now := _now()
	for pp in pending_plucks.duplicate():
		if now >= pp.at - 0.005:
			_play(plucks[pp.m], -8.0 + randf() * 2.0)
			pending_plucks.erase(pp)
	# which layers: energy with hysteresis, floored by ⏎'s force and held by the afterglow
	var e := energy
	if now < force_until:
		e = max(e, ON[2] + 1.0)
	var c := _clock()
	for i in range(1, 6):
		var want: bool = e >= ON[i] if not layer_on[i] else (e >= ON[i] - HYST or now < hold_until)
		if want != layer_on[i]:
			layer_on[i] = want
			var cur := _db(i, now)
			if want:  # in on the next beat, over one beat
				var wait: float = ceil(c / BEAT) * BEAT - c
				fades[i] = {"from": cur, "to": GAIN[i], "start": now + wait, "dur": BEAT}
			else:     # out at the next bar, over two bars
				var waitb: float = ceil(c / BAR) * BAR - c
				fades[i] = {"from": cur, "to": OFF_DB, "start": now + waitb, "dur": BAR * 2.0}
	for i in 6:
		sync.set_sync_stream_volume(i, _db(i, now))
	# brightness from typing speed (exponential 600 Hz..14 kHz), smoothed ~0.3 s
	var drive: float = clamp(max(float(keys_per_s), energy / 3.0) / 12.0, 0.0, 1.0)
	var target := 600.0 * pow(14000.0 / 600.0, drive)
	cutoff = lerp(cutoff, target, 0.05)
	if lpf:
		lpf.cutoff_hz = cutoff
	# idle: never a hard stop, just quieter after 5 minutes
	var idle := now - last_key
	AudioServer.set_bus_volume_db(bus, -12.0 if idle < 300.0 else lerp(-12.0, -30.0, clamp((idle - 300.0) / 20.0, 0.0, 1.0)))


func _db(i: int, now: float) -> float:
	var f: Dictionary = fades[i]
	if now <= f.start:
		return f.from
	if f.dur <= 0.0 or now >= f.start + f.dur:
		return f.to
	# fade in linear amplitude so it sounds even, not in dB
	var a0 := db_to_linear(f.from)
	var a1 := db_to_linear(f.to)
	return linear_to_db(lerp(a0, a1, (now - f.start) / f.dur))
