# Hyperdrive's music: typing-driven vertical layering (see music.py for the sound).
#
# Energy picks which 4-bar loops play (they run sample-locked in one
# AudioStreamSynchronized); typing speed opens a low-pass on the Music bus; each
# key plays a pluck from the chord under it, quantised to the next 16th; a send
# is a drop (impact now, filter held open, layers held for 8 bars). Sustained
# momentum shifts the whole track up a gear at a bar line (faster and a whole
# tone higher); it shifts back down slowly. It never falls to silence: the pad
# is always there, and idling only fades it down.
extends Node

const BPM := 126.0
const BEAT := 60.0 / BPM          # in stream seconds; wall time is this / gear speed
const BAR := BEAT * 4.0
const S16 := BEAT / 4.0
const LOOP := BAR * 4.0
const ON := [0.0, 4.0, 10.0, 16.0, 24.0, 34.0]   # energy at which each layer comes in
const HYST := 3.0                                 # ...and goes out this far below
const GAIN := [-6.0, -5.0, -3.0, -6.0, -7.0, -9.0]
const OFF_DB := -60.0
const CHORD_TONES := [[69, 72, 76, 81, 84, 88], [69, 72, 81, 84], [72, 76, 79, 84, 88, 91], [74, 79, 86, 91]]
const GEARS := [1.0, 1.122462, 1.259921]          # 126, 141, 159 BPM: up a whole tone each
const GEAR_UP := [30.0, 40.0]                     # energy held for 2 bars to reach gear 1, 2
const GEAR_DOWN := 20.0                           # below this for 4 bars: down one gear
const VERSION := "4"

var dir := ""
var ready_ok := false
var enabled := false
var err := ""
var player: AudioStreamPlayer
var sync: AudioStreamSynchronized
var plucks := {}
var impact: AudioStreamWAV
var pool: Array[AudioStreamPlayer] = []
var lpf: AudioEffectLowPassFilter
var bus := -1
var t0 := 0.0               # wall-clock fallback, when the stream gives no position
var layer_on: Array[bool] = [true, false, false, false, false, false]
var fades: Array = []       # per layer: {from, to, start, dur}, wall seconds
var cutoff := 600.0
var bus_db := -12.0
var hold_until := 0.0       # afterglow: layers can't drop out before this
var force_until := 0.0      # after a send, at least the kick tier
var open_until := 0.0       # after a send, the filter stays wide open
var last_pluck_at := -1.0   # wall time of the 16th a pluck is already waiting for
var pending_plucks: Array = []
var last_key := 0.0
var last_t := 0.0
var gear := 0
var gear_bar := -1          # last bar index seen, for bar-line gear changes
var up_since := -1.0
var down_since := -1.0
var render_thread: Thread
# your voice in the track: short grains of your passing takes, snapped to the
# chord under them and placed on the 8th-note grid; a pass is answered by a
# little phrase of them on the next bar
var sampling := true
var samples: Array = []      # {wav: AudioStreamWAV, f0, len}
var grains: Array[AudioStreamPlayer] = []
var grain_tw := {}           # player -> its envelope tween, killed before the player is reused
var last_8th := -1
var answer_until := 0.0
var script_dir := ""


func setup(data_dir: String, sdir: String, on: bool) -> void:
	dir = data_dir
	script_dir = sdir
	enabled = on
	last_key = _now()
	for i in 6:
		fades.append({"from": OFF_DB, "to": OFF_DB, "start": 0.0, "dur": 0.0})
	if _version_ok():
		_load()
	else:  # first run: render the stems off the main thread (a few seconds)
		render_thread = Thread.new()
		render_thread.start(func(): OS.execute("python3", [script_dir.path_join("music.py"), dir]))


func _version_ok() -> bool:
	var f := dir + "/version"
	return FileAccess.file_exists(f) and FileAccess.get_file_as_string(f).strip_edges() == VERSION


func _exit_tree() -> void:
	if render_thread:  # a reload mid-render waits for it rather than orphaning it
		render_thread.wait_to_finish()


func _now() -> float:
	return Time.get_ticks_msec() / 1000.0


func _speed() -> float:
	return GEARS[gear]


func bpm() -> int:
	return int(round(BPM * _speed()))


func _load() -> void:
	bus = AudioServer.get_bus_index("Music")
	if bus < 0:
		AudioServer.add_bus()
		bus = AudioServer.bus_count - 1
		AudioServer.set_bus_name(bus, "Music")
		AudioServer.add_bus_effect(bus, AudioEffectLowPassFilter.new())
		var rev := AudioEffectReverb.new()
		rev.wet = 0.15
		rev.room_size = 0.6
		AudioServer.add_bus_effect(bus, rev)
		AudioServer.add_bus_effect(bus, AudioEffectHardLimiter.new())
	for i in AudioServer.get_bus_effect_count(bus):
		var fx := AudioServer.get_bus_effect(bus, i)
		if fx is AudioEffectLowPassFilter:
			lpf = fx
	AudioServer.set_bus_volume_db(bus, bus_db)
	sync = AudioStreamSynchronized.new()
	var names := ["0-pad", "1-hats", "2-kick", "3-bass", "4-arp", "5-lead"]
	sync.stream_count = names.size()
	for i in names.size():
		var w := _wav(names[i], true)
		if w == null:
			err = "music: missing " + names[i] + ".wav (python3 + numpy needed)"
			printerr(err)
			return
		sync.set_sync_stream(i, w)
		sync.set_sync_stream_volume(i, OFF_DB)
	for m in [69, 72, 74, 76, 79, 81, 84, 86, 88, 91]:
		plucks[m] = _wav("pluck-%d" % m, false)
	impact = _wav("impact", false)
	if impact == null or plucks.values().has(null):
		err = "music: missing one-shot wavs (python3 + numpy needed)"
		printerr(err)
		return
	player = AudioStreamPlayer.new()
	player.stream = sync
	player.bus = "Music"
	add_child(player)
	for i in 8:
		var p := AudioStreamPlayer.new()
		p.bus = "Music"
		add_child(p)
		pool.append(p)
	for i in 6:
		var g := AudioStreamPlayer.new()
		g.bus = "Music"
		add_child(g)
		grains.append(g)
	ready_ok = true
	if enabled:
		_start()


func _wav(name: String, loop: bool) -> AudioStreamWAV:
	var path := dir + "/" + name + ".wav"
	if not FileAccess.file_exists(path):
		return null
	var w := AudioStreamWAV.load_from_file(path)
	if w and loop:
		w.loop_mode = AudioStreamWAV.LOOP_FORWARD
		w.loop_begin = 0
		w.loop_end = int(round(LOOP * w.mix_rate))
	return w


func _start() -> void:
	# fresh state, and every playing layer fades in from silence over a beat
	pending_plucks.clear()
	last_pluck_at = -1.0
	up_since = -1.0
	down_since = -1.0
	gear_bar = -1
	var now := _now()
	last_t = now
	for i in 6:
		sync.set_sync_stream_volume(i, OFF_DB)
		fades[i] = {"from": OFF_DB, "to": GAIN[i] if layer_on[i] else OFF_DB, "start": now, "dur": BEAT}
	player.pitch_scale = _speed()
	player.play()
	t0 = now + AudioServer.get_output_latency()


func set_enabled(on: bool) -> void:
	enabled = on
	if not ready_ok:
		return
	if on and not player.playing:
		_start()
	elif not on:
		player.stop()
		for p in pool:
			p.stop()
		pending_plucks.clear()


func _clock() -> float:
	# Where the listener is in the loop, in stream seconds: the stream's own
	# position (so device changes and drift can't skew the grid), less what is
	# still in the output buffer.
	var pos := player.get_playback_position()
	if pos > 0.0:
		var heard := pos + (AudioServer.get_time_since_last_mix() - AudioServer.get_output_latency()) * _speed()
		return fposmod(heard, LOOP)
	return fposmod((_now() - t0) * _speed(), LOOP)


func groove() -> Dictionary:
	# Where the beat is, for the games: phase within the current 8th note (0..1,
	# as heard) and the 8th's length in wall seconds. Empty while silent.
	if not (ready_ok and enabled):
		return {}
	var e := BEAT / 2.0
	var heard := _clock()
	return {"phase": fposmod(heard, e) / e, "len": e / _speed(), "beats": heard / BEAT}


func key() -> void:
	last_key = _now()
	if not (ready_ok and enabled):
		return
	var c := _clock()
	var lead := AudioServer.get_output_latency() * _speed()  # it can't be heard sooner than this
	var n16 := int(ceil((c + lead) / S16 - 0.001))         # the next 16th it can land on
	var next16 := n16 * S16
	var at := last_key + (next16 - c) / _speed()          # when the listener hears it
	if absf(at - last_pluck_at) < S16 / _speed() * 0.5:
		return  # one pluck per 16th; extra keys just feed the energy
	last_pluck_at = at
	var tones: Array = CHORD_TONES[(n16 / 16) % 4]  # the chord under that 16th (integer: float floor misfiled bar 4)
	pending_plucks.append({"at": at, "m": tones[randi() % tones.size()]})


func drop() -> void:
	# a send: the impact lands now (it answers her key), the filter opens and
	# stays open for 2 bars, the kick is forced for 4, everything is held for 8
	last_key = _now()
	if not (ready_ok and enabled):
		return
	_play(impact, 0.0, 1.0)
	var bar := BAR / _speed()
	open_until = last_key + bar * 2.0
	force_until = last_key + bar * 4.0
	hold_until = last_key + bar * 8.0


func add_sample(path: String, hz: float, passed: bool) -> void:
	if path == "" or not FileAccess.file_exists(path) or hz <= 0.0:
		return
	var w := AudioStreamWAV.load_from_file(path)
	if w == null:
		return
	samples.append({"wav": w, "f0": hz, "len": w.get_length()})
	if samples.size() > 6:
		samples.pop_front()
	if passed:
		answer_until = _now() + BAR / _speed() * 2.0  # the next bar answers you


func _grain(bar: int) -> void:
	var s: Dictionary = samples[randi() % samples.size()]
	if float(s.len) < 0.5:
		return
	# snap the take's pitch to a chord tone near your voice (an octave under the plucks)
	var tones: Array = CHORD_TONES[bar % 4]
	var best := 0.0
	for m in tones:
		var hz := 440.0 * pow(2.0, (float(m) - 12.0 - 69.0) / 12.0)
		if best == 0.0 or absf(log(hz / float(s.f0))) < absf(log(best / float(s.f0))):
			best = hz
	var g: AudioStreamPlayer = null
	for p in grains:
		if not p.playing:
			g = p
			break
	if g == null:
		return
	var dur := BEAT / 2.0 / _speed() * 0.9
	g.stream = s.wav
	g.pitch_scale = clamp(best / float(s.f0), 0.5, 2.0) * _speed()
	g.volume_db = -50.0
	g.play(randf_range(0.1, max(0.1, float(s.len) - dur * 2.0 - 0.1)))
	if grain_tw.has(g) and grain_tw[g].is_valid():
		grain_tw[g].kill()
	var tw := create_tween()  # 10 ms in, hold, 40 ms out: no clicks
	grain_tw[g] = tw
	tw.tween_property(g, "volume_db", -15.0, 0.01)
	tw.tween_interval(dur)
	tw.tween_property(g, "volume_db", -60.0, 0.04)
	tw.tween_callback(g.stop)


func touch() -> void:
	last_key = _now()  # voice counts as activity too


func _play(s: AudioStream, db: float, pitch: float) -> void:
	for p in pool:
		if not p.playing:
			p.stream = s
			p.volume_db = db
			p.pitch_scale = pitch
			p.play()
			return


func update(energy: float, keys_per_s: int) -> void:
	if render_thread and not render_thread.is_alive():
		render_thread.wait_to_finish()
		render_thread = null
		if _version_ok():
			_load()
		else:
			err = "music: rendering the loops failed (needs python3 with numpy)"
			printerr(err)
	if not (ready_ok and enabled):
		return
	var now := _now()
	var dt: float = clamp(now - last_t, 0.0, 0.25)
	last_t = now
	# plucks: played early by the output latency, so they are heard on the 16th
	var lat := AudioServer.get_output_latency()
	for pp in pending_plucks.duplicate():
		if now >= pp.at - lat - 0.004:
			_play(plucks[pp.m], -8.0 + randf() * 2.0, _speed())
			pending_plucks.erase(pp)
	var c := _clock()
	_gears(energy, now, fposmod(c + AudioServer.get_output_latency() * _speed(), LOOP))
	if sampling and not samples.is_empty():
		var e8 := int(c / (BEAT / 2.0))
		if e8 != last_8th:
			last_8th = e8
			var p: float = clamp((energy - 6.0) / 60.0, 0.04, 0.3)
			if now < answer_until:
				p = 0.75
			if randf() < p:
				_grain(int(c / BAR))
	# which layers: energy with hysteresis, floored by a send's force, held by the afterglow
	var e := energy
	if now < force_until:
		e = max(e, ON[2] + 1.0)
	for i in range(1, 6):
		var want: bool = e >= ON[i] if not layer_on[i] else (e >= ON[i] - HYST or now < hold_until)
		if want != layer_on[i]:
			layer_on[i] = want
			var cur := _db(i, now)
			if want:  # in on the next beat, over one beat
				var wait: float = (ceil(c / BEAT) * BEAT - c) / _speed()
				fades[i] = {"from": cur, "to": GAIN[i], "start": now + wait, "dur": BEAT / _speed()}
			else:     # out at the next bar, over two bars
				var waitb: float = (ceil(c / BAR) * BAR - c) / _speed()
				fades[i] = {"from": cur, "to": OFF_DB, "start": now + waitb, "dur": BAR * 2.0 / _speed()}
	for i in 6:
		sync.set_sync_stream_volume(i, _db(i, now))
	# brightness from typing speed: 600 Hz..14 kHz, smoothed in log-Hz with τ 0.3 s
	var drive: float = clamp(max(float(keys_per_s), energy / 3.0) / 12.0, 0.0, 1.0)
	var target := 600.0 * pow(14000.0 / 600.0, drive)
	if now < open_until:
		target = 14000.0
	var k := 1.0 - exp(-dt / 0.3)
	cutoff = exp(lerp(log(cutoff), log(target), k))
	if lpf:
		lpf.cutoff_hz = cutoff
	# idle: never a hard stop, just quieter after 5 minutes; both ways glide
	var idle := now - last_key
	var want_db: float = -12.0 if idle < 300.0 else lerp(-12.0, -30.0, clamp((idle - 300.0) / 20.0, 0.0, 1.0))
	bus_db = lerp(bus_db, want_db, 1.0 - exp(-dt / 0.4))
	AudioServer.set_bus_volume_db(bus, bus_db)


func _gears(energy: float, now: float, c: float) -> void:
	# sustained momentum shifts up a gear, at a bar line, so the beat never
	# stumbles mid-bar; it comes back down one gear at a time
	var up_at: float = GEAR_UP[gear] if gear < GEARS.size() - 1 else INF
	if energy >= up_at:
		if up_since < 0.0:
			up_since = now
	else:
		up_since = -1.0
	if energy < GEAR_DOWN and gear > 0 and now >= hold_until:
		if down_since < 0.0:
			down_since = now
	else:
		down_since = -1.0
	var bar := int(c / BAR)
	if bar == gear_bar:
		return
	gear_bar = bar
	var bar_s := BAR / _speed()
	if up_since >= 0.0 and now - up_since >= bar_s * 2.0:
		gear += 1
		up_since = -1.0
	elif down_since >= 0.0 and now - down_since >= bar_s * 4.0:
		gear -= 1
		down_since = -1.0
	else:
		return
	player.pitch_scale = _speed()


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
