# Hyperdrive: a hyper-brain console that floats beside the Cove.
#
# Type fast and messy; Enter sends the line to hyperdrived, which decodes it into
# one clean instruction (shown as a card). Enter again runs it as its own
# headless agent, many in parallel, each a bubble. Answers land in the panel:
# rate them good/bad or just type a reply to the selected bubble.
#
# Keys (Emacs line editing: C-a C-e C-b C-f C-d C-k C-u C-w C-y, M-b M-f M-d M-⌫;
#  ⌘C copies the line or the answer, ⌘V pastes text or an image)
#   type ⏎        send what you typed (to the selected bubble, or a new one)
#   ⌘⏎            build it for real here: a Claude that edits and runs things
#   ⌘O / ⌘P       hand the selected bubble to a Cove termling / pull it back
#   ⌘/            every key, big
#   ⏎ (empty)     run the top decoded card       esc  drop it / clear / deselect
#   tab ⇧tab      select next / previous bubble  ⌘J   jump to the next new answer
#   ⌘→ ⌘←         good / bad (bad = the agent tries again another way)
#   ⌘⌫            dismiss the selected bubble    ⌘↑ ⌘↓ scroll the answer
#   ⌘T            float on top or not        ⌘[ ⌘] move to the previous / next screen
#   ⌘F            fullscreen                     ⌘S   save a screenshot   ⌘Q quit
extends Node2D

const DIR := "/tmp/cove/hyperdrive"
const STATE := DIR + "/state.json"
const INBOX := DIR + "/inbox"
const SHOT := DIR + "/shot.png"
const SHOG_H := 150.0

var font: Font                 # SF Pro (UI)
var fbold: Font
var mono: Font                 # SF Mono (input, previews)
var energy := 0.0              # momentum: builds with typing, ⏎ boosts it, fades slowly
var home := ""                 # ⌘H: the agent un-targeted lines go to
var line_locked := false       # a line's target is fixed at its first key, so a
var line_target := ""          #   click or ⌘J mid-line can't redirect it
var ready_at := {}             # pid -> when its card became ready (no blind double-⏎)
var music: Node               # Music.gd: typing-driven layered loops (⌘M)
var music_on := false
var spotify_mode := "learn" if OS.get_name() == "macOS" else "off"
var spotify_status := "starting"
var spotify_t := 0.0
var spotify_pulse := 0.0
var spotify_shape := 0
var spotify_hit := ""
var spotify_hit_at := 0.0
var visual_socket := PacketPeerUDP.new()
var visual_rx_at := -10.0
var visual_events := 0
var visual_lag_ms := 0.0
var visual_queue: Array[Dictionary] = []
var song_pulse := 0.0
var song_beat_at := 0.0
var song_beat_len := 0.0
var song_beat_index := 0
var dance_beats := -1.0  # beat position in the audible song, sampled once per frame
var input_shake := 0.0
const SPOTIFY_CONTROL := DIR + "/spotify-control.json"
var logo_tex: Texture2D        # logo C's chevrons, drawn beside the wordmark
var voice: Dictionary = {}     # from the daemon: on, live, finals, err, mic
var voice_seen := {}           # phrase ids already used
var voice_init := false
var caret_x := 0.0             # the caret glides instead of jumping
var key_t := 0.0               # when the last character landed (it pops in)
var input := ""
var cur := 0                   # caret index into input
var kill_ring := ""
var line_gen := 0
var card_order := "typed"     # C-t: "typed" (oldest on top) or "decoded" (ready ones on top, in the order they finished)
var top_pid := ""             # the card on top, which ⏎ acts on
var top_at := 0.0             # when it became the top (⏎ waits a moment after any change)
var card_off := 0             # first of the scrolling cards (the top one, which ⏎ acts on, never scrolls)
var card_pan := 0.0           # trackpad travel not yet a whole card
var cards_rect := Rect2()
var answer_rect := Rect2()
const CARDS_SHOWN := 3        # cards under the pinned top one             # bumps each time a line is sent or cleared
var voice_want := false       # ⌘D: at home through the voice-training helper, away by dictation
var voice_home: Node          # Voice.gd
var games: Node2D             # Games.gd: floating games your typing plays (⌘G)
var games_mode := "all"
var sampling := true          # ⌘⇧M: your passing takes as grains in the music
var images: Array[String] = []  # pasted images waiting to go with the next line
var times: Array[float] = []
var streak := 0
var total := 0
var hue := 0.78
var stars: Array = []
var ripples: Array = []
var jobs: Array = []           # from state.json
var pending: Array = []
var running := 0
var alert := ""
var max_running := 8
var selected := ""             # job id
var seen := {}                 # job id -> updated time already looked at
var state_t := 0.0
var poll_t := 0.0
var blink := 0.0
var answer: RichTextLabel
var shog: Sprite2D
var anims := {}
var anim := "think"
var anim_t := 0.0
var bubble_pos := {}           # job id -> Vector2 (drawn this frame)
var dragging := false
var drag_from := Vector2i.ZERO
var last_spawn := -100.0
var swarm: Array = []          # flying shoggoths: {sp, a, t, v, sc, spin}
var sparks: Array = []         # {p, v, t, h}
var pops: Array = []           # floating combo text: {text, pos, t, size, h}
var shake := 0.0
var flash := 0.0
var caret := Vector2(60, 120)
var help_on := false
var last_key := 0.0
var auto_sent := {}            # pid -> true: ⏎ pressed while it decoded, runs when ready
var decode_t := {}             # pid -> when this window first saw it decoding
var win_saved := ""
var save_t := 0.0
var script_mtime := 0
var reload_err := ""
var demo_left := 0
var picker_on := false         # ⌘I: pick a Claude running in the Cove to bring in
var picker_i := 0
var picker_q := ""            # type to filter the ⌘I list
var agents: Array = []
var demo_keep: Array = ["", 0]             # touch DIR/demo to fake a typing burst (for testing the effects)


func _ready() -> void:
	Engine.max_fps = 60
	var z := 1.5
	if FileAccess.file_exists(ZOOM_FILE):
		z = float(FileAccess.get_file_as_string(ZOOM_FILE))
	get_window().content_scale_factor = clamp(z, 0.8, 3.0)
	if not _restore_window():
		var scr := DisplayServer.screen_get_usable_rect(DisplayServer.get_primary_screen())
		DisplayServer.window_set_size(Vector2i(scr.size * 0.9))
		DisplayServer.window_set_position(scr.position + (scr.size - DisplayServer.window_get_size()) / 2)
	DisplayServer.window_move_to_foreground()
	script_mtime = _scripts_mtime()
	font = _sysfont(["SF Pro Text", "SF Pro", "Helvetica Neue"], 500)
	fbold = _sysfont(["SF Pro Display", "SF Pro", "Helvetica Neue"], 700)
	mono = _sysfont(["SF Mono", "Menlo"], 500)
	for i in 160:
		stars.append(Vector3(randf(), randf(), randf_range(0.2, 1.0)))
	DirAccess.make_dir_recursive_absolute(INBOX)
	answer = RichTextLabel.new()
	answer.focus_mode = Control.FOCUS_NONE
	answer.mouse_filter = Control.MOUSE_FILTER_IGNORE
	answer.scroll_active = true
	answer.bbcode_enabled = true
	answer.add_theme_font_override("normal_font", font)
	answer.add_theme_font_override("bold_font", fbold)
	answer.add_theme_font_override("mono_font", mono)
	answer.add_theme_font_size_override("normal_font_size", 18)
	answer.add_theme_font_size_override("bold_font_size", 18)
	answer.add_theme_font_size_override("mono_font_size", 15)
	answer.add_theme_constant_override("line_separation", 5)
	answer.add_theme_color_override("default_color", Color(1, 1, 1, 0.9))
	add_child(answer)
	_load_shoggoth()
	var ms = load("res://Music.gd")  # a broken Music.gd leaves the music off, not the window
	if ms is GDScript and ms.can_instantiate():
		music = ms.new()
		add_child(music)
		music.setup(DIR + "/music", ProjectSettings.globalize_path("res://"), music_on)
	var gs = load("res://Games.gd")  # a broken Games.gd leaves the games out, not the window
	if gs is GDScript and gs.can_instantiate():
		games = gs.new()
		add_child(games)
		games.setup(self, games_mode)
	var vs = load("res://Voice.gd")
	if vs is GDScript and vs.can_instantiate():
		voice_home = vs.new()
		add_child(voice_home)
		voice_home.setup(DIR, func(): return line_gen)
		voice_home.phrase.connect(_home_phrase)
	if music:
		music.sampling = sampling
	var limg := Image.load_from_file(ProjectSettings.globalize_path("res://mark.png"))
	if limg:
		logo_tex = ImageTexture.create_from_image(limg)
	visual_socket.bind(0, "127.0.0.1")
	_spotify_control()
	_poll()
	_ensure_daemon()
	get_tree().create_timer(2.5).timeout.connect(_shot)


func _ensure_daemon() -> void:
	# hyperdrived writes a heartbeat every second; (re)start it while that is
	# stale. Its own lock makes extra starts harmless.
	if not _daemon_down():
		return
	var now := _now()
	if now - last_spawn < 10.0:
		return
	last_spawn = now
	var py := ProjectSettings.globalize_path("res://hyperdrived.py")
	var pid := OS.create_process("/bin/sh", ["-c", "exec python3 \"$0\" >> %s/hyperdrived.log 2>&1" % DIR, py])
	print("hyperdrive: started hyperdrived pid %d" % pid)


func _daemon_down() -> bool:
	return Time.get_unix_time_from_system() - state_t > 4.0


func _sysfont(names: Array, weight: int) -> Font:
	var f := SystemFont.new()
	f.font_names = PackedStringArray(names)
	f.font_weight = weight
	f.subpixel_positioning = TextServer.SUBPIXEL_POSITIONING_AUTO
	return f


func _load_shoggoth() -> void:
	# the standalone repo bundles the sheets; inside the Cove they live in its assets
	var dir := ProjectSettings.globalize_path("res://").path_join("assets/shoggoth/")
	if not FileAccess.file_exists(dir + "sheets.json"):
		dir = ProjectSettings.globalize_path("res://").path_join("../assets/characters/shoggoth/")
	var meta = JSON.parse_string(FileAccess.get_file_as_string(dir + "sheets.json"))
	if typeof(meta) != TYPE_DICTIONARY:
		return
	for n in meta:
		var img := Image.load_from_file(dir + n + ".png")
		if img == null:
			continue
		var m: Dictionary = meta[n]
		anims[n] = {"tex": ImageTexture.create_from_image(img), "w": int(m.w), "h": int(m.h),
			"cols": int(m.cols), "frames": int(m.frames), "fps": float(m.fps)}
	shog = Sprite2D.new()
	shog.region_enabled = true
	shog.z_index = 0  # children draw after the panel background
	add_child(shog)


func _poll() -> void:
	var s = JSON.parse_string(FileAccess.get_file_as_string(STATE))
	if typeof(s) != TYPE_DICTIONARY:
		return
	state_t = float(s.get("t", 0))
	jobs = s.get("jobs", [])
	pending = s.get("pending", [])
	running = int(s.get("running", 0))
	max_running = int(s.get("max", 8))
	alert = str(s.get("alert", ""))
	agents = s.get("agents", [])
	spotify_status = str(s.get("spotify", "starting"))
	voice = s.get("voice", {})
	for f in voice.get("finals", []):
		if not voice_seen.has(f.id):
			voice_seen[f.id] = true
			if voice_init:  # phrases from before this window started are not replayed
				_voice_phrase(str(f.text))
	voice_init = true
	for p in pending:
		if p.status == "ready" and not ready_at.has(p.pid):
			ready_at[p.pid] = _now()
	if FileAccess.file_exists(DIR + "/shot-now"):  # a screenshot as it is, no demo burst
		DirAccess.remove_absolute(DIR + "/shot-now")
		_shot()
	if FileAccess.file_exists(DIR + "/demo"):
		DirAccess.remove_absolute(DIR + "/demo")
		demo_left = 160
		demo_keep = [input, cur]
	if selected != "" and _job(selected).is_empty():
		selected = ""
	_show_answer()


func _job(id: String) -> Dictionary:
	for j in jobs:
		if j.id == id:
			return j
	return {}


func _send(req: Dictionary) -> void:
	var name := "%d-%d" % [Time.get_ticks_usec(), randi() % 100000]
	var part := INBOX + "/" + name + ".part"
	var f := FileAccess.open(part, FileAccess.WRITE)
	if f == null:
		return
	f.store_string(JSON.stringify(req))
	f.close()
	DirAccess.rename_absolute(part, INBOX + "/" + name + ".json")
	poll_t = 0.6  # look for the daemon's answer soon


func _show_answer() -> void:
	var j := _job(selected if selected != "" else rd_job)
	if j.is_empty():
		var n := 0
		for x in jobs:
			if x.status == "done" and not _is_seen(x):
				n += 1
		answer.text = "[color=#ffffff88]type what's in your head and hit ⏎. messy is fine.\n\n" \
			+ "%d running · %d new answers (⌘J)[/color]" % [running, n]
		return
	if selected != "":
		seen[j.id] = j.updated
	var reading: bool = str(j.id) == rd_job and rd_chunks.size() > 0
	var live: bool = j.status == "cove" and str(j.get("live", "")) != ""
	var hist: Array = j.get("history", [])
	var t := ""
	for hi in hist.size():
		var h: Dictionary = hist[hi]
		var who: String = h.role
		if reading and not live and hi == hist.size() - 1 and who != "you":
			t += _reader_render()  # the newest answer, stepping through
			continue
		var body := _md(str(h.text))
		var old := hi < hist.size() - 2
		t += ("[color=#c9a0ff]you:[/color] " if who == "you" else "") + ("[color=#ffffff99]" + body + "[/color]" if old else body) + "\n\n"
	if j.status == "cove":
		var cs := str(j.get("cove", "starting"))
		t += "[color=#7fc4ff]in the Cove · %s[/color]\n\n" % {"busy": "cooking…", "idle": "waiting for you",
			"gone": "its agent has exited", "asleep": "asleep (a message wakes it)", "starting": "starting…"}.get(cs, cs)
		if live:
			t += _reader_render() if reading else _md(str(j.live))
	if j.status in ["queued", "running"]:
		t += "[color=#ffffff66]… working[/color]"
	elif j.status == "error":
		t += "[color=#ff8888]%s[/color]" % str(j.answer).replace("[", "[lb]")
	if answer.text != t:
		var sb := answer.get_v_scroll_bar()
		var keep := sb.value
		answer.parse_bbcode(t)
		if reading:
			sb.value = keep  # the reader glides to the eye-line from here
		elif _now() >= rd_hold_until:
			sb.value = keep
			follow_end = true  # new text: glide down to it, unless you just scrolled


var _re_bold := RegEx.create_from_string("\\*\\*(.+?)\\*\\*")
var _re_code := RegEx.create_from_string("`([^`]+)`")
var _re_head := RegEx.create_from_string("(?m)^#{1,4} +(.+)$")


const KW := ["def", "class", "return", "if", "elif", "else", "for", "while", "in", "import", "from", "as", "with",
	"try", "except", "finally", "raise", "pass", "break", "continue", "and", "or", "not", "is", "None", "True", "False",
	"lambda", "yield", "async", "await", "func", "var", "const", "let", "fn", "pub", "struct", "enum", "impl", "match",
	"case", "esac", "then", "fi", "do", "done", "function", "export", "local", "echo", "new", "this", "null", "true",
	"false", "extends", "static", "void", "int", "float", "bool", "string", "type", "interface", "mut", "use", "mod"]
var _re_tok := RegEx.create_from_string("(#[^\\n]*|//[^\\n]*)|(\"(?:[^\"\\\\\\n]|\\\\.)*\"|'(?:[^'\\\\\\n]|\\\\.)*')|\\b(\\d+(?:\\.\\d+)?)\\b|\\b([A-Za-z_][A-Za-z0-9_]*)\\b")


func _hl(code: String) -> String:
	# One pass over a code block: comments, strings, numbers, keywords, calls.
	var out := ""
	var at := 0
	for m in _re_tok.search_all(code):
		out += code.substr(at, m.get_start() - at).replace("[", "[lb]")
		var tok := m.get_string().replace("[", "[lb]")
		var col := ""
		if m.get_string(1) != "":
			col = "#6b7394"
		elif m.get_string(2) != "":
			col = "#a6e3a1"
		elif m.get_string(3) != "":
			col = "#fab387"
		elif m.get_string(4) in KW:
			col = "#cba6f7"
		elif code.substr(m.get_end(), 1) == "(":
			col = "#89b4fa"
		out += ("[color=%s]%s[/color]" % [col, tok]) if col != "" else tok
		at = m.get_end()
	return out + code.substr(at).replace("[", "[lb]")


func _md(t: String) -> String:
	# Agent answers: ``` blocks highlighted, then headings, **bold**, `code`.
	var parts := t.split("```")
	if parts.size() >= 3:
		var o := ""
		for i in parts.size():
			if i % 2 == 1:
				var body: String = parts[i]
				var nl := body.find("\n")
				var lang := body.substr(0, nl).strip_edges() if nl >= 0 else ""
				if nl >= 0 and lang.length() < 15 and not " " in lang:
					body = body.substr(nl + 1)
				o += "[bgcolor=#0b0d18][code]" + _hl(body.rstrip("\n")) + "[/code][/bgcolor]\n"
			else:
				o += _md_inline(parts[i])
		return o
	return _md_inline(t)


func _md_inline(t: String) -> String:
	t = t.replace("[", "[lb]")
	t = _hl_prose(t)
	t = _re_head.sub(t, "[b]$1[/b]", true)
	t = _re_bold.sub(t, "[b]$1[/b]", true)
	t = _re_code.sub(t, "[code][color=#9fe0ff]$1[/color][/code]", true)
	return t


func _is_seen(j: Dictionary) -> bool:
	return seen.has(j.id) and float(seen[j.id]) >= float(j.updated)


func _now() -> float:
	return Time.get_ticks_msec() / 1000.0


func _rate() -> int:
	var now := _now()
	while times.size() > 0 and now - times[0] > 1.0:
		times.pop_front()
	return times.size()


func _type(ch: String) -> void:
	if not line_locked:
		line_locked = true
		line_target = _target_now()
	key_t = _now()
	if music:
		music.key()
	if games:
		games.key(ch)  # it only watches: the line below is unchanged by it
	input = input.substr(0, cur) + ch + input.substr(cur)
	cur += ch.length()
	total += 1
	times.append(_now())
	streak += 1
	hue = fmod(hue + 0.013, 1.0)
	last_key = _now()
	var was := energy
	energy = min(energy + 0.45, 45.0)
	var surge := was < 10.0 and energy >= 10.0
	var synced := _audio_visuals_live()
	if surge:
		_pop("MACH 1 💥", 64)
		if not synced:
			_boom()
	var r := _heat()
	input_shake = 16.0 if surge else minf(input_shake + 0.6 + r * 0.35, 16.0)
	if not synced:
		_key_sparks(r, 0.0)
		shake = input_shake
	if spotify_mode == "match":
		_spotify_pulse(ceili(input_shake), "fill" if surge or streak % 25 == 0 else "")
	if dance_beats < 0 and randf() < clamp(r / 14.0, 0.06, 0.7):
		_spawn_shog(false)
	if streak > 0 and streak % 25 == 0:
		var words := ["HYPER", "FASTER", "ZOOM", "GO GO GO", "UNHINGED", "WARP", "MORE", "SHOGGOTH SURGE"]
		_pop("×%d %s" % [streak, words[randi() % words.size()]], 40 + min(streak / 25, 6) * 8)
		if not synced:
			flash = 1.0
			for i in 4 + min(streak / 25, 8):
				_spawn_shog(i == 0)


func _key_sparks(r: int, age: float) -> void:
	ripples.append({"pos": caret, "t": age, "hue": hue})
	for i in 3 + mini(r, 12):
		if sparks.size() < 500:
			sparks.append({"p": caret, "v": Vector2(randf_range(-260, 260), randf_range(-420, -60)) * (1.0 + r * 0.08),
				"t": age, "h": fmod(hue + randf() * 0.2, 1.0)})


func _pop(text: String, size: int) -> void:
	var vs := get_viewport_rect().size
	pops.append({"text": text, "pos": Vector2(randf_range(vs.x * 0.15, vs.x * 0.55), randf_range(vs.y * 0.35, vs.y * 0.7)),
		"t": 0.0, "size": size, "h": hue})


func _spawn_shog(big: bool) -> void:
	if anims.is_empty() or swarm.size() > 60:
		return
	var names: Array = anims.keys()
	var n: String = names[randi() % names.size()]
	var sp := Sprite2D.new()
	sp.region_enabled = true
	sp.texture = anims[n].tex
	add_child(sp)
	var vs := get_viewport_rect().size
	var dir := 1.0 if randf() < 0.5 else -1.0
	sp.position = Vector2(-80.0 if dir > 0 else vs.x + 80.0, randf_range(160, vs.y - 60))
	sp.flip_h = dir < 0
	var px: float = randf_range(50, 110) * (2.4 if big else 1.0)
	swarm.append({"sp": sp, "a": n, "t": randf() * 3.0, "v": Vector2(dir * randf_range(240, 560), randf_range(-70, 70)),
		"sc": px / float(anims[n].h), "spin": randf_range(-0.4, 0.4)})


func _select(step: int) -> void:
	if jobs.is_empty():
		selected = ""
		return
	var i := -1
	for k in jobs.size():
		if jobs[k].id == selected:
			i = k
	i = (i + step + jobs.size()) % jobs.size() if i >= 0 else (0 if step > 0 else jobs.size() - 1)
	selected = jobs[i].id
	_show_answer()


func _next_new() -> void:
	for j in jobs:
		if j.status == "done" and not _is_seen(j):
			selected = j.id
			_show_answer()
			return


func _unhandled_input(e: InputEvent) -> void:
	if e is InputEventKey and e.pressed and not e.echo and games:
		games.tap()  # every key taps the beat lane (Tab, Enter, anything); it only watches
	if e is InputEventKey and e.pressed:
		var k: Key = e.keycode
		if picker_on:
			_picker_key(e)
			return
		if help_on and not (e.meta_pressed and k == KEY_SLASH):
			help_on = false
			if k == KEY_ESCAPE:
				return
		if e.ctrl_pressed and _emacs(k):
			return
		if e.alt_pressed and _emacs_meta(k):
			return
		if e.meta_pressed and (k == KEY_ENTER or k == KEY_KP_ENTER):
			var bp := _top_ready()
			if not bp.is_empty():  # ⌘⏎: build it for real (edits, runs) right here
				_send({"kind": "confirm", "pid": bp.pid, "flip": true})
				_burst()
				_pop("RESEARCH" if bp.get("kind") == "build" else "BUILD", 52)
				flash = 0.8
			else:
				_autorun(true)
			return
		if e.meta_pressed:
			match k:
				KEY_Q:
					_save_window(true)
					get_tree().quit()
				KEY_F: _toggle_fullscreen()
				KEY_T: _toggle_on_top()
				KEY_EQUAL, KEY_PLUS: _zoom(0.15)
				KEY_MINUS: _zoom(-0.15)
				KEY_0: _zoom(0.0)
				KEY_BRACKETRIGHT: _move_screen(1)
				KEY_BRACKETLEFT: _move_screen(-1)
				KEY_S when e.shift_pressed:
					if not e.echo:
						_cycle_spotify()
				KEY_S: _shot()
				KEY_G:
					if games and not e.echo:
						games_mode = games.cycle()
						_pop("games: " + games_mode, 36)
						_save_window(true)
				KEY_J: _next_new()
				KEY_SLASH: help_on = not help_on
				KEY_M when e.shift_pressed:
					sampling = not sampling
					if music:
						music.sampling = sampling
					_pop("♪ your voice in the track" if sampling else "♪ no voice samples", 40)
				KEY_M:
					if spotify_mode == "match":
						spotify_mode = "learn"
						_spotify_control()
					music_on = not music_on
					if music:
						music.set_enabled(music_on)
					_pop("♪ MUSIC ON · faster as you go" if music_on else "♪ off", 44)
				KEY_D:
					voice_want = not voice_want
					if voice_home:
						voice_home.want = voice_want
					_sync_voice()
					var at_home: bool = voice_home != null and voice_home.active()
					_pop(("LISTENING · voice training" if at_home else "LISTENING") if voice_want else "mic off", 44)
				KEY_Z:
					_send({"kind": "undo"})
					_pop("↶ UNDO", 48)
				KEY_H:
					home = "" if selected == "" or home == selected else selected
					_pop("⌂ HOME" if home != "" else "⌂ cleared", 44)
				KEY_I:
					_send({"kind": "list_agents"})
					agents = []  # show "looking…" until the fresh list lands, never a stale one
					picker_on = true
					picker_i = 0
					picker_q = ""
				KEY_O:
					if selected != "":
						_send({"kind": "to_cove", "id": selected})
						_pop("→ COVE", 44)
				KEY_P:
					if selected != "":
						_send({"kind": "pull_back", "id": selected})
						_pop("← COME BACK", 44)
				KEY_A: cur = 0
				KEY_E: cur = input.length()
				KEY_B: cur = max(0, cur - 1)
				KEY_C: DisplayServer.clipboard_set(input if input != "" else answer.get_parsed_text())
				KEY_X:
					DisplayServer.clipboard_set(input)
					_set_input("")
				KEY_V: _paste()
				KEY_RIGHT: _verdict(true)
				KEY_LEFT: _verdict(false)
				KEY_BACKSPACE:
					if selected != "":
						_send({"kind": "dismiss", "id": selected})
						selected = ""
				KEY_UP: answer.get_v_scroll_bar().value -= 120
				KEY_DOWN: answer.get_v_scroll_bar().value += 120
			return
		match k:
			KEY_ENTER, KEY_KP_ENTER:
				if input.strip_edges() != "" or not images.is_empty():
					_send({"kind": "intent", "text": input.strip_edges(), "images": images.duplicate(),
						"target": _target() if _target() != "" else null, "home": home if home != "" else null})
					energy = min(energy + 6.0, 45.0)
					if not _audio_visuals_live():
						_boom()
					_pop(["SENT", "LAUNCHED", "GONE", "WHOOSH", "NEXT!"][randi() % 5], 54)
					_set_input("")
					images.clear()
					selected = ""  # the next line starts fresh: home or a new agent
					_show_answer()
					_burst()
				else:
					var p := _top_ready()
					if not p.is_empty():
						_send({"kind": "confirm", "pid": p.pid, "flip": false})
						_pop("BUILD" if p.get("kind") == "build" else "RESEARCH", 44)
						_burst()
					else:
						_autorun(false)
			KEY_ESCAPE:
				_escape()
			KEY_TAB:
				_select(-1 if e.shift_pressed else 1)
				if line_locked:  # the line follows only an explicit tab
					line_target = selected
					_pop("→ " + _clip(str(_job(selected).get("title", "")), 20), 34)
			KEY_LEFT: cur = max(0, cur - 1)
			KEY_RIGHT: cur = min(input.length(), cur + 1)
			KEY_HOME: cur = 0
			KEY_END: cur = input.length()
			KEY_BACKSPACE:
				if cur > 0:
					input = input.substr(0, cur - 1) + input.substr(cur)
					cur -= 1
				elif input == "" and not images.is_empty():
					images.pop_back()
			KEY_DELETE:
				input = input.substr(0, cur) + input.substr(cur + 1)
			_:
				if e.unicode >= 32 and not e.alt_pressed:
					_type(char(e.unicode))
	elif e is InputEventMouseButton and e.pressed and e.button_index in [MOUSE_BUTTON_WHEEL_UP, MOUSE_BUTTON_WHEEL_DOWN]:
		var d: float = (-1.0 if e.button_index == MOUSE_BUTTON_WHEEL_UP else 1.0) * max(e.factor, 1.0)
		_scroll_at(e.position - position, d * 40.0)
	elif e is InputEventPanGesture:  # trackpad two-finger scroll
		_scroll_at(e.position - position, e.delta.y * 18.0)
	elif e is InputEventMouseButton and e.button_index == MOUSE_BUTTON_LEFT:
		if e.pressed:
			for id in bubble_pos:
				if tile_rects.has(id) and (tile_rects[id] as Rect2).has_point(e.position - position):
					selected = id
					_show_answer()
					return
		dragging = e.pressed
		drag_from = DisplayServer.mouse_get_position() - DisplayServer.window_get_position()
	elif e is InputEventMouseMotion and dragging:
		DisplayServer.window_set_position(DisplayServer.mouse_get_position() - drag_from)


func _scroll_at(at: Vector2, px: float) -> void:
	# The wheel or trackpad scrolls whatever is under the pointer: the answer
	# (and holds the reader still a while), or the cards under the pinned one.
	if answer_rect.has_point(at):
		answer.get_v_scroll_bar().value += px
		rd_hold_until = _now() + 6.0
		rd_scroll = -1.0
	elif cards_rect.has_point(at) and pending.size() > 1 + CARDS_SHOWN:
		card_pan += px
		while absf(card_pan) >= 40.0:
			card_off = clamp(card_off + (1 if card_pan > 0 else -1), 0, pending.size() - 1 - CARDS_SHOWN)
			card_pan -= 40.0 * signf(card_pan)


# --- line editing (Emacs keys) -------------------------------------------------
func _set_input(t: String) -> void:
	input = t
	cur = t.length()
	if t == "":
		line_locked = false
		line_gen += 1


func _word_left(i: int) -> int:
	while i > 0 and input[i - 1] == " ":
		i -= 1
	while i > 0 and input[i - 1] != " ":
		i -= 1
	return i


func _word_right(i: int) -> int:
	var n := input.length()
	while i < n and input[i] == " ":
		i += 1
	while i < n and input[i] != " ":
		i += 1
	return i


func _kill(a: int, b: int) -> void:
	if b <= a:
		return
	kill_ring = input.substr(a, b - a)
	input = input.substr(0, a) + input.substr(b)
	cur = a


func _emacs(k: Key) -> bool:
	match k:
		KEY_A: cur = 0
		KEY_E: cur = input.length()
		KEY_B: cur = max(0, cur - 1)
		KEY_F: cur = min(input.length(), cur + 1)
		KEY_D: input = input.substr(0, cur) + input.substr(cur + 1)
		KEY_H:
			if cur > 0:
				_kill(cur - 1, cur)
		KEY_K: _kill(cur, input.length())
		KEY_U: _kill(0, cur)
		KEY_W: _kill(_word_left(cur), cur)
		KEY_Y:
			for ch in kill_ring:
				_type(ch)
		KEY_G: _escape()
		KEY_N: _select(1)
		KEY_P: _select(-1)
		KEY_T:
			card_order = "decoded" if card_order == "typed" else "typed"
			card_off = 0
			_pop("order: " + ("the order they finished decoding" if card_order == "decoded" else "the order you typed them"), 30)
		KEY_V:
			answer.get_v_scroll_bar().value += 200
			rd_hold_until = _now() + 6.0
			rd_scroll = -1.0
		_: return _reader_key(k)
	return true


func _emacs_meta(k: Key) -> bool:
	match k:
		KEY_B: cur = _word_left(cur)
		KEY_F: cur = _word_right(cur)
		KEY_D: _kill(cur, _word_right(cur))
		KEY_BACKSPACE: _kill(_word_left(cur), cur)
		KEY_V: answer.get_v_scroll_bar().value -= 200
		_: return false
	return true


func _escape() -> void:
	if input != "" or not images.is_empty():
		_set_input("")
		images.clear()
	elif not pending.is_empty():
		_send({"kind": "reject", "pid": _top().pid})  # the card on top, as shown
	else:
		selected = ""
		_show_answer()


func _paste() -> void:
	if DisplayServer.clipboard_has_image():
		var img := DisplayServer.clipboard_get_image()
		if img != null and not img.is_empty():
			var path := DIR + "/img-%d.png" % Time.get_ticks_usec()
			img.save_png(path)
			images.append(path)
			_burst()
			return
	var t := DisplayServer.clipboard_get().replace("\n", " ")
	for ch in t:
		_type(ch)


func _ordered() -> Array:
	# Both orders are stable: the top only changes when you act on it (or, with
	# nothing ready, when the first card finishes), and a card that finishes
	# decoding goes after the ready ones, never ahead of them.
	var base: Array = pending
	if card_order == "decoded":
		var ready: Array = []
		var rest: Array = []
		for p in pending:
			if p.status == "ready":
				ready.append(p)
			else:
				rest.append(p)
		ready.sort_custom(func(a, b): return float(ready_at.get(a.pid, 0.0)) < float(ready_at.get(b.pid, 0.0)))
		base = ready + rest
	# switched to a project (a tile selected): its cards come first, in the same order
	if selected == "":
		return base
	var sj := _job(selected)
	var folder := str(sj.get("dir", sj.get("cwd", "")))
	var mine: Array = []
	var others: Array = []
	for p in base:
		var hit: bool = str(p.get("target", "")) == selected or (folder != "" and str(p.get("dir", "")) == folder)
		if hit:
			mine.append(p)
		else:
			others.append(p)
	return mine + others


func _top() -> Dictionary:
	var o := _ordered()
	var t: Dictionary = o[0] if not o.is_empty() else {}
	var id := str(t.get("pid", ""))
	if id != top_pid:
		top_pid = id
		top_at = _now()
	return t


func _top_ready() -> Dictionary:
	# The card ⏎ runs is always the one on top, and only once it has been on
	# top, and ready, for a moment: a fast double ⏎ can't run something unseen.
	var p := _top()
	if p.is_empty() or p.status != "ready":
		return {}
	if _now() - max(float(ready_at.get(p.pid, _now())), top_at) < 0.35:
		return {}
	return p


func _verdict(good: bool) -> void:
	var j := _job(selected)
	if j.is_empty() or j.status != "done":
		return
	_send({"kind": "verdict", "id": selected, "good": good})
	if good:
		_burst()


func _burst() -> void:
	send_t = _now()
	if spotify_mode == "match":
		_spotify_pulse(21, "kick")
	if music:  # every send (⏎, ⌘⏎, run-when-ready, voice) is a drop
		music.drop()
	if _audio_visuals_live():
		return
	var c := get_viewport_rect().size * Vector2(0.3, 0.6)
	if selected != "" and bubble_pos.has(selected):
		c = bubble_pos[selected]
	for i in 4:
		ripples.append({"pos": c, "t": -i * 0.07, "hue": hue})


func _toggle_fullscreen() -> void:
	var w := get_window()
	w.mode = Window.MODE_WINDOWED if w.mode == Window.MODE_FULLSCREEN else Window.MODE_FULLSCREEN


# ⌘= / ⌘- scale the whole UI (kept across restarts); ⌘0 resets it.
const ZOOM_FILE := DIR + "/zoom.txt"

func _zoom(step: float) -> void:
	var w := get_window()
	var z: float = 1.5 if step == 0.0 else clamp(w.content_scale_factor + step, 0.8, 3.0)
	w.content_scale_factor = z
	var f := FileAccess.open(ZOOM_FILE, FileAccess.WRITE)
	if f:
		f.store_string(str(z))


func _toggle_on_top() -> void:
	var w := get_window()
	w.always_on_top = not w.always_on_top


func _move_screen(step: int) -> void:
	var n := DisplayServer.get_screen_count()
	var w := get_window()
	var was_full := w.mode == Window.MODE_FULLSCREEN
	if was_full:
		w.mode = Window.MODE_WINDOWED
	w.current_screen = (w.current_screen + step + n) % n
	var scr := DisplayServer.screen_get_usable_rect(w.current_screen)
	w.position = scr.position + (scr.size - w.size) / 2
	if was_full:
		w.mode = Window.MODE_FULLSCREEN


func _shot() -> void:
	var img := get_viewport().get_texture().get_image()
	if img:
		img.save_png(SHOT)


func _spotify_pulse(shape: int, hit: String) -> void:
	spotify_shape = shape
	spotify_pulse = Time.get_unix_time_from_system()
	if hit != "":
		spotify_hit = hit
		spotify_hit_at = spotify_pulse
	_spotify_control()


func _spotify_control() -> void:
	if spotify_mode == "off":
		if FileAccess.file_exists(SPOTIFY_CONTROL):
			DirAccess.remove_absolute(SPOTIFY_CONTROL)
		return
	var tmp := SPOTIFY_CONTROL + ".part"
	var f := FileAccess.open(tmp, FileAccess.WRITE)
	if f:
		f.store_string(JSON.stringify({"mode": spotify_mode, "keys": total, "at": Time.get_unix_time_from_system(),
			"visual_events": visual_events, "visual_lag_ms": visual_lag_ms,
			"visual_port": visual_socket.get_local_port() if visual_socket.is_bound() else 0,
			"pulse": spotify_pulse, "shape": spotify_shape, "hit": spotify_hit, "hit_at": spotify_hit_at}))
		f.close()
		DirAccess.rename_absolute(tmp, SPOTIFY_CONTROL)


func _cycle_spotify() -> void:
	if OS.get_name() != "macOS":
		_pop("Spotify needs macOS", 40)
		return
	match spotify_mode:
		"off": spotify_mode = "learn"
		"learn":
			spotify_mode = "match"
			music_on = false
			if music:
				music.set_enabled(false)
		"match": spotify_mode = "off"
	_spotify_control()
	_save_window(true)
	_pop("Spotify · " + spotify_mode, 40)


func _audio_visuals_live() -> bool:
	return spotify_mode == "match" and _now() - visual_rx_at < 0.6


func groove() -> Dictionary:
	if _audio_visuals_live() and song_beat_len > 0:
		var age := Time.get_unix_time_from_system() - song_beat_at
		var eighth := song_beat_len * 0.5
		if age < 2 * song_beat_len:
			return {"phase": fposmod(age, eighth) / eighth, "len": eighth,
				"beats": song_beat_index + age / song_beat_len}
	return music.groove() if music else {}


func motion_phase(free_phase: float, beats_per_cycle: float = 1.0) -> float:
	return TAU * dance_beats / beats_per_cycle if dance_beats >= 0 else free_phase


func _dance_frame(a: Dictionary, free_frame: float) -> int:
	if dance_beats < 0:
		return int(free_frame) % int(a.frames)
	# Longer sheets keep the full pose sequence across a two-, four- or eight-beat phrase.
	var beats_per_loop := clampf(pow(2.0, roundf(log(float(a.frames) / 12.0) / log(2.0))), 1, 8)
	return floori(fposmod(dance_beats, beats_per_loop) * float(a.frames) / beats_per_loop)


func _audio_visuals(dt: float) -> void:
	song_pulse *= exp(-dt / 0.14)
	input_shake = maxf(0.0, input_shake - dt * 30.0)
	var wall := Time.get_unix_time_from_system()
	while visual_socket.get_available_packet_count() > 0:
		var packet = JSON.parse_string(visual_socket.get_packet().get_string_from_utf8())
		if spotify_mode != "match" or not packet is Dictionary:
			continue
		visual_rx_at = _now()
		if packet.has("at") and absf(wall - float(packet.at)) < 0.25 and visual_queue.size() < 64:
			visual_queue.append(packet)
	if not _audio_visuals_live():
		visual_queue.clear()
		song_beat_len = 0.0
		return
	# The queue clock predicts when samples play. Allow half a display frame
	# for drawing; discard old hits after a stalled or suspended window.
	for i in range(visual_queue.size() - 1, -1, -1):
		var event := visual_queue[i]
		var age := wall - float(event.at)
		if age < -minf(dt * 0.5, 0.009):
				continue
		visual_queue.remove_at(i)
		if age > 0.12:
			continue
		visual_events += 1
		visual_lag_ms = lerpf(visual_lag_ms, 1000.0 * age, 0.15)
		var strength := clampf(float(event.strength), 0.0, 1.5)
		match str(event.kind):
			"beat":
				var at := float(event.at)
				if at <= song_beat_at:
					continue
				var elapsed := at - song_beat_at
				song_beat_index += roundi(clampf(elapsed / song_beat_len, 1.0, 4.0)) if song_beat_len > 0 else 1
				song_beat_at = at
				song_beat_len = float(event.beat)
				song_pulse = maxf(song_pulse, strength * exp(-maxf(age, 0.0) / 0.14))
			"tap", "fill_start", "fill":
				_key_sparks(roundi(strength * 9), maxf(0, age))
				shake = maxf(shake, input_shake * (1.0 if event.kind != "tap" else 0.75))
				if event.kind == "fill_start":
					_spawn_shog(true)
					ripples.append({"pos": caret, "t": maxf(age, 0.0), "hue": hue, "boom": true})
				if event.kind != "tap":
					song_pulse = maxf(song_pulse, strength)
			"kick":
				_boom()
				song_pulse = 1.0


func _process(dt: float) -> void:
	_audio_visuals(dt)
	var previous_dance_beat := floori(dance_beats)
	var timing := groove()
	dance_beats = float(timing.get("beats", -1.0))
	if dance_beats < 0 and _audio_visuals_live():
		# Before a tempo lock, step on heard attacks and ease into the pose.
		var since_attack := Time.get_unix_time_from_system() - song_beat_at
		if since_attack >= 0 and since_attack < 1.5:
			dance_beats = song_beat_index + 0.70 * (1.0 - exp(-since_attack / 0.18))
	if music_on and dance_beats >= 0:
		song_pulse = exp(-6.0 * fposmod(dance_beats, 1.0))
	spotify_t += dt
	if spotify_t >= 2.0 and spotify_mode != "off":
		spotify_t = 0.0
		_spotify_control()
	_reader_tick(dt)
	_reader_place(dt)
	poll_t += dt
	if poll_t > 0.7:
		poll_t = 0.0
		_poll()
		_ensure_daemon()
		_sync_voice()
	save_t += dt
	if save_t > 1.0:
		save_t = 0.0
		_save_window(false)
		_check_reload()
	blink += dt
	if demo_left > 0:
		for i in 4:
			_type("asdfjkl;"[randi() % 8])
		demo_left -= 4
		if demo_left <= 0:
			_shot()
			input = str(demo_keep[0])  # put back whatever was typed before the demo
			cur = int(demo_keep[1])
	energy = max(0.0, energy * exp(-dt / 9.0))
	if music:
		music.update(energy, _rate())
	var r := _heat()
	if r == 0 and times.is_empty():
		if _now() - last_key > 4.0:  # a pause costs a little, slowly
			streak = max(0, streak - int(ceil(dt * 3)))
	for rp in ripples:
		rp.t += dt
	ripples = ripples.filter(func(rp): return rp.t < 0.7)
	shake = max(0.0, shake - dt * 30.0)
	flash = max(0.0, flash - dt * 2.5)
	position = Vector2(randf_range(-shake, shake), randf_range(-shake, shake))
	for sk in sparks:
		sk.t += dt
		sk.v.y += 900.0 * dt
		sk.p += sk.v * dt
	sparks = sparks.filter(func(sk): return sk.t < 0.9)
	for pp in pops:
		pp.t += dt
	pops = pops.filter(func(pp): return pp.t < 1.4)
	var spawn_beat := floori(dance_beats) != previous_dance_beat if dance_beats >= 0 else randf() < r * 0.004
	if r >= 5 and spawn_beat:
		_spawn_shog(false)
	var vsz := get_viewport_rect().size
	var keep: Array = []
	for f in swarm:
		var sp: Sprite2D = f.sp
		f.t += dt
		sp.position += (f.v as Vector2) * dt * (1.0 + r * 0.07)
		var a: Dictionary = anims[f.a]
		var fr := _dance_frame(a, f.t * a.fps * (1.0 + r * 0.05))
		sp.region_rect = Rect2((fr % a.cols) * a.w, (fr / a.cols) * a.h, a.w, a.h)
		sp.scale = Vector2(f.sc, f.sc) * (1.0 + (0.19 * song_pulse if dance_beats >= 0 or _audio_visuals_live() else 0.08 * sin(f.t * 9.0)))
		sp.rotation = sin(motion_phase(f.t * 3.0, 2.0)) * f.spin
		sp.modulate = Color(1, 1, 1, 0.85)
		if sp.position.x < -200 or sp.position.x > vsz.x + 200:
			sp.queue_free()
		else:
			keep.append(f)
	swarm = keep
	var speed := (0.02 + r * 0.05) * (1.0 + 0.45 * song_pulse)
	for i in stars.size():
		var s: Vector3 = stars[i]
		s.x -= speed * s.z * dt
		if s.x < 0:
			s = Vector3(1.0, randf(), randf_range(0.2, 1.0))
		stars[i] = s
	_layout()
	_animate_shoggoth(dt, r)
	queue_redraw()


var layout_top := 240.0        # where tiles and the answer panel start (below the cards)

func _layout() -> void:
	var vs := get_viewport_rect().size
	var top := layout_top
	answer.position = Vector2(vs.x * 0.5 + 26, top + 72)
	answer.size = Vector2(vs.x * 0.5 - 76, vs.y - top - 136)


func _animate_shoggoth(dt: float, r: int) -> void:
	if shog == null or anims.is_empty():
		return
	var want := "think" if r < 2 else ("flap" if r < 7 else "tentacles")
	if want != anim and anims.has(want):
		anim = want
		anim_t = 0.0
	var a: Dictionary = anims[anim]
	anim_t += dt
	var fr := _dance_frame(a, anim_t * a.fps * (1.0 + r * 0.06))
	shog.texture = a.tex
	shog.region_rect = Rect2((fr % a.cols) * a.w, (fr / a.cols) * a.h, a.w, a.h)
	var sc: float = SHOG_H / float(a.h) * (1.0 + 0.05 * min(r, 10) / 10.0)
	shog.scale = Vector2(sc * (1.0 + 0.10 * song_pulse), sc * (1.0 - 0.07 * song_pulse))
	var vs := get_viewport_rect().size
	shog.position = Vector2(vs.x - 85, 118 + 7.0 * song_pulse)


# --- look: one small design system (palette, rounded panels, pills, keycaps) ----
const C_BG := Color(0.04, 0.045, 0.075, 0.94)
const C_PANEL := Color(0.075, 0.085, 0.13, 0.92)
const C_EDGE := Color(1, 1, 1, 0.07)
const C_DIM := Color(1, 1, 1, 0.5)
const C_RUN := Color(0.35, 0.8, 1.0)
const C_DONE := Color(0.4, 0.92, 0.62)
const C_YOU := Color(1.0, 0.36, 0.62)
const C_ERR := Color(1.0, 0.42, 0.42)
const C_COVE := Color(0.5, 0.62, 1.0)
const C_GOOD := Color(1.0, 0.82, 0.3)
const C_BUILD := Color(1.0, 0.62, 0.25)
const C_QUEUE := Color(0.6, 0.6, 0.72)
var tile_rects := {}           # job id -> Rect2, for clicks


func _rbox(r: Rect2, bg: Color, radius: int = 12, edge: Color = Color(0, 0, 0, 0), bw: int = 0) -> void:
	var sb := StyleBoxFlat.new()
	sb.bg_color = bg
	sb.set_corner_radius_all(radius)
	sb.anti_aliasing = true
	if bw > 0:
		sb.border_color = edge
		sb.set_border_width_all(bw)
	draw_style_box(sb, r)


func _glow(r: Rect2, c: Color, radius: int, strength: float) -> void:
	for i in 4:
		var g := 3.0 + i * 5.0
		_rbox(r.grow(g), Color(c.r, c.g, c.b, strength * (0.16 - i * 0.035)), radius + int(g))


func _pill(pos: Vector2, text: String, col: Color, size: int = 15, filled: bool = false) -> float:
	var w := fbold.get_string_size(text, 0, -1, size).x + 22
	var r := Rect2(pos, Vector2(w, size + 14))
	_rbox(r, Color(col.r, col.g, col.b, 0.95 if filled else 0.14), int(r.size.y / 2), Color(col.r, col.g, col.b, 0.5), 0 if filled else 1)
	draw_string(fbold, pos + Vector2(11, size + 3), text, HORIZONTAL_ALIGNMENT_LEFT, -1, size,
		Color(0.05, 0.05, 0.1) if filled else col)
	return w


func _keycap(pos: Vector2, key: String, size: int = 15) -> float:
	var w: float = max(size + 14, mono.get_string_size(key, 0, -1, size).x + 16)
	var r := Rect2(pos, Vector2(w, size + 13))
	_rbox(Rect2(r.position + Vector2(0, 2), r.size), Color(0, 0, 0, 0.5), 6)
	_rbox(r, Color(0.2, 0.22, 0.32, 1.0), 6, Color(1, 1, 1, 0.16), 1)
	draw_string(mono, pos + Vector2((w - mono.get_string_size(key, 0, -1, size).x) / 2, size + 3), key,
		HORIZONTAL_ALIGNMENT_LEFT, -1, size, Color.WHITE)
	return w


# A prompt row: [[key, label], ...]; key "" = plain text. Returns the end x.
func _prompts(pos: Vector2, items: Array, size: int, maxx: float) -> float:
	var x := pos.x
	for it in items:
		var key := str(it[0])
		var label := str(it[1])
		var need := font.get_string_size(label, 0, -1, size).x + (60.0 if key != "" else 0.0)
		if x + need > maxx:
			break
		if key != "":
			x += _keycap(Vector2(x, pos.y), key, size - 2) + 7
		draw_string(font, Vector2(x, pos.y + size + 1), label, HORIZONTAL_ALIGNMENT_LEFT, -1, size, Color(1, 1, 1, 0.85))
		x += font.get_string_size(label, 0, -1, size).x + 24
	return x


func _state(j: Dictionary) -> Array:
	# [colour, word] for a job's tile and panel header.
	var st := str(j.get("status", ""))
	if j.get("verdict") == "good":
		return [C_GOOD, "★ good"]
	match st:
		"queued": return [C_QUEUE, "queued"]
		"running": return [C_RUN, "running " + _ago(float(j.get("started", j.get("created", 0))))]
		"done": return [C_YOU if not _is_seen(j) else C_DONE, "new answer" if not _is_seen(j) else "done"]
		"error": return [C_ERR, "failed"]
		"cove":
			var cs := str(j.get("cove", "starting"))
			if j.get("pull", false):
				return [C_COVE, "coming back…"]
			return [C_YOU if cs == "idle" else (C_COVE if cs != "gone" else C_QUEUE),
				{"busy": "in Cove · cooking", "idle": "in Cove · waiting for you", "gone": "in Cove · exited"}.get(cs, "in Cove · starting")]
	return [C_QUEUE, st]


var _fit_cache := {}


func _fit(text: String, f: Font, size: int, w: float) -> String:
	var key := "%d|%d|%d|%s" % [f.get_instance_id(), size, int(w), text.substr(0, 300)]
	if _fit_cache.has(key):
		return _fit_cache[key]
	if _fit_cache.size() > 400:
		_fit_cache.clear()
	var out := _fit_raw(text, f, size, w)
	_fit_cache[key] = out
	return out


func _fit_raw(text: String, f: Font, size: int, w: float) -> String:
	if text.length() < 300 and f.get_string_size(text, 0, -1, size).x <= w:
		return text
	# Cut to about the right length first: measuring a long answer once per
	# dropped character froze the window (thousands of shapings a frame).
	var t := text.substr(0, int(w / (size * 0.4)) + 2)
	while t.length() > 1 and f.get_string_size(t + "…", 0, -1, size).x > w:
		t = t.substr(0, t.length() - 1)
	return t.strip_edges() + "…"


func _ago(t: float) -> String:
	var s := int(Time.get_unix_time_from_system() - t)
	return "%d:%02d" % [s / 60, s % 60] if s >= 0 else ""


func _draw() -> void:
	var vs := get_viewport_rect().size
	var W := vs.x
	var H := vs.y
	var r := _heat()
	var ink := Color.from_hsv(hue, 0.5, 1.0)
	var t := _now()
	_rbox(Rect2(Vector2.ZERO, vs), C_BG, 18, Color.from_hsv(hue, 0.6, 0.9, 0.35 + min(r, 10) * 0.04), 2)
	for s in stars:
		var sl: float = 1.5 + min(r, 16) * min(r, 16) * 0.5 * s.z
		draw_rect(Rect2(s.x * W, s.y * H, sl, 1.5 + (1.0 if r > 6 else 0.0)), Color.from_hsv(fmod(hue + s.z * 0.2, 1.0), 0.3 + r * 0.03, 1.0, 0.12 + 0.35 * s.z))
	for k in 3:  # ribbons that get wilder with momentum
		var pts := PackedVector2Array()
		var amp: float = (10.0 + min(r, 30) * 7.0) * (1.0 + 0.35 * song_pulse) + 16 * song_pulse
		for xi in 41:
			var xx: float = W * xi / 40.0
			pts.append(Vector2(xx, H * (0.3 + k * 0.22) + sin(xx * 0.006 * (k + 1) + motion_phase(t * (1.5 + k + r * 0.15), 4.0 / (k + 1))) * amp
				+ sin(xx * 0.021 + motion_phase(t * 3.1 * (k + 1), 2.0 / (k+1))) * amp * 0.3))
		draw_polyline(pts, Color.from_hsv(fmod(hue + k * 0.15, 1.0), 0.7, 1.0, 0.07 + min(r, 30) * 0.006 + song_pulse * 0.22), 2.0 + min(r, 30) * 0.25 + song_pulse * 2.0, true)
	_draw_voice_ribbon(W, H, t)
	_draw_reader_bar(t)
	if flash > 0.0:
		_rbox(Rect2(Vector2.ZERO, vs), Color.from_hsv(hue, 0.6, 1.0, flash * 0.2), 18)
	if r >= 6:  # warp: the frame itself pulses
		_rbox(Rect2(Vector2.ZERO, vs), Color(0, 0, 0, 0), 18, Color.from_hsv(fmod(hue + 0.5, 1.0), 0.9, 1.0, 0.55), int(2 + min(r, 16) * 0.6))

	# --- top bar: wordmark + stat pills
	var hs: int = 30 + min(r, 12)
	var wx := 28.0
	if logo_tex:
		var lh := 44.0
		var lw: float = lh * logo_tex.get_width() / float(logo_tex.get_height())
		draw_texture_rect(logo_tex, Rect2(24 + sin(motion_phase(t * (3.0 + r * 0.5))) * min(r, 20) * 0.25, 14, lw, lh), false)
		wx = 34.0 + lw
	var word := "HYPERDRIVE"
	for ci in word.length():
		var ch := word[ci]
		var wob: float = sin(motion_phase(t * (4.0 + r * 0.4)) + ci * 0.7) * min(r, 24) * 0.35
		draw_string(fbold, Vector2(wx, 50 + wob), ch, HORIZONTAL_ALIGNMENT_LEFT, -1, hs, Color.from_hsv(fmod(hue + ci * 0.03 * min(r, 10) / 10.0, 1.0), 0.5, 1.0))
		wx += fbold.get_string_size(ch, 0, -1, hs).x
	var n_new := 0
	for j in jobs:
		if j.status == "done" and not _is_seen(j):
			n_new += 1
	var px: float = wx + 26.0
	px += _pill(Vector2(px, 25), "● %d / %d running" % [running, max_running], C_RUN, 15, running > 0) + 10
	px += _pill(Vector2(px, 25), "%d new" % n_new, C_YOU, 15, n_new > 0) + 10
	px += _pill(Vector2(px, 25), "%d keys/s" % _rate(), ink, 15, _rate() >= 6) + 10
	var mach: float = energy / 10.0
	px += _pill(Vector2(px, 25), "MACH %.1f" % mach, Color.from_hsv(fmod(hue + 0.5, 1.0), 0.7, 1.0), 15, mach >= 1.0) + 10
	var mtxt := "♪ off ⌘M"
	if music and music.err != "":
		mtxt = "♪ needs numpy"
	elif music_on:
		mtxt = "♪ %d bpm" % (music.bpm() if music else 126)
	px += _pill(Vector2(px, 25), mtxt, Color(0.55, 0.9, 0.8), 15, music_on) + 10
	if spotify_mode != "off":
		px += _pill(Vector2(px, 25), "Spotify " + spotify_mode + " · " + _clip(spotify_status, 38), C_YOU, 15, spotify_mode == "match") + 10
	if voice_home and voice_home.listening():
		var hc := Color(1.0, 0.75, 0.4).lerp(Color.WHITE, 0.2 + 0.2 * sin(motion_phase(t * 4.0)))
		px += _pill(Vector2(px, 25), "● voice training · %d/%d Hz" % [int(voice_home.targets.pass_f0), int(voice_home.targets.target_f0)], hc, 15, true) + 10
	elif voice_want and voice_home and voice_home.active():
		px += _pill(Vector2(px, 25), "○ voice: starting helper…", Color(1.0, 0.75, 0.4), 15) + 10
	if voice.get("on", false):
		var vc := Color(1.0, 0.36, 0.62).lerp(Color.WHITE, 0.3 + 0.3 * sin(motion_phase(t * 6.0)))
		px += _pill(Vector2(px, 25), "● listening · " + _clip(str(voice.get("mic", "")), 18), vc, 15, true) + 10
	if home != "":
		px += _pill(Vector2(px, 25), "⌂ " + _clip(str(_job(home).get("title", "?")), 18), C_COVE, 15) + 10
	if not swarm.is_empty():
		px += _pill(Vector2(px, 25), "%d shoggoths" % swarm.size(), Color(0.7, 0.55, 1.0), 15) + 10
	if streak >= 10:
		draw_string(fbold, Vector2(W - 430, 54), "×%d" % streak, HORIZONTAL_ALIGNMENT_RIGHT, 200, 30 + min(streak / 10, 30),
			Color.from_hsv(fmod(hue + 0.3, 1.0), 0.7, 1.0))

	# --- input
	var box := Rect2(24, 76, W - 190, 80)
	_glow(box, ink, 16, 0.4 + min(r, 10) * 0.08)
	_rbox(box, Color(0.09, 0.1, 0.16, 0.98), 16, Color.from_hsv(hue, 0.6, 1.0, 0.45 + min(r, 10) * 0.05), 2)
	_rbox(Rect2(box.position + Vector2(2, 2), Vector2(box.size.x - 4, box.size.y * 0.45)), Color(1, 1, 1, 0.025), 14)  # top sheen
	var tid := _target()
	var tgt := "→ new agent" if tid == "" else ("→ ⌂ " if tid == home and selected == "" else "→ ") + _clip(str(_job(tid).get("title", "?")), 22)
	var chip := _pill(box.position + Vector2(16, 24), tgt, C_COVE if tid != "" else C_DIM, 15)
	var x0 := box.position.x + 16 + chip + 14
	var FS := 30
	var maxw := box.end.x - x0 - 20
	var pre := input.substr(0, cur)
	var post := input.substr(cur)
	while pre.length() > 0 and mono.get_string_size(pre, 0, -1, FS).x > maxw * 0.8:
		pre = pre.substr(1)
	var fresh: float = clamp((_now() - key_t) / 0.12, 0.0, 1.0)  # 0 = this frame's key
	var body := pre.substr(0, pre.length() - 1) if fresh < 1.0 and pre.length() > 0 else pre
	draw_string(mono, Vector2(x0, box.position.y + 51), body, HORIZONTAL_ALIGNMENT_LEFT, -1, FS, Color(0.93, 0.94, 1.0))
	if body.length() < pre.length():  # the newest character lands big and bright, then settles
		var lx := x0 + mono.get_string_size(body, 0, -1, FS).x
		var big: int = int(FS * (1.0 + 0.45 * (1.0 - fresh)))
		draw_string(mono, Vector2(lx, box.position.y + 51 + (big - FS) * 0.3), pre.right(1), HORIZONTAL_ALIGNMENT_LEFT, -1, big,
			Color.WHITE.lerp(ink, 1.0 - fresh))
	var cx := x0 + mono.get_string_size(pre, 0, -1, FS).x
	caret_x = cx if abs(caret_x - cx) > 400 else lerp(caret_x, cx, 0.55)
	caret = Vector2(caret_x, box.position.y + 40)
	var solid: bool = _now() - key_t < 0.6
	if solid or fmod(blink, 1.0) < 0.55:
		_glow(Rect2(caret_x + 1, box.position.y + 20, 4, 40), ink, 2, 0.6 if solid else 0.3)
		_rbox(Rect2(caret_x + 1, box.position.y + 20, 4, 40), ink, 2)
	draw_string(mono, Vector2(cx + 7, box.position.y + 51), post, HORIZONTAL_ALIGNMENT_LEFT, max(0.0, box.end.x - cx - 30), FS, Color.WHITE)
	if input == "" and r == 0:
		draw_string(font, Vector2(x0 + 12, box.position.y + 50), "dump what's in your head… messy is fine",
			HORIZONTAL_ALIGNMENT_LEFT, -1, 24, Color(1, 1, 1, 0.25))
	if not images.is_empty():
		_pill(Vector2(box.end.x - 150, box.position.y - 14), "+ %d image%s" % [images.size(), "" if images.size() == 1 else "s"], ink, 13, true)

	# --- hint row: what the keys do right now, as keycaps
	var hy := box.end.y + 14
	var live := str(voice.get("live", ""))
	if voice.get("on", false) and live != "":
		draw_string(font, Vector2(28, hy + 18), "● " + live + ("" if live.ends_with("…") else " …"), HORIZONTAL_ALIGNMENT_LEFT, W - 380, 18,
			Color(1.0, 0.6, 0.8))
	else:
		_prompts(Vector2(28, hy), _hint(), 17, W - 700)
	_keycap(Vector2(W - 330, hy), "⌘/", 15)
	draw_string(font, Vector2(W - 290, hy + 18), "all keys", HORIZONTAL_ALIGNMENT_LEFT, -1, 16, C_DIM)

	# --- decoded cards
	var y := hy + 46
	var y0 := y
	card_off = clamp(card_off, 0, max(0, pending.size() - 1 - CARDS_SHOWN))
	var ord := _ordered()
	_top()
	var rows: Array = []
	if not ord.is_empty():
		rows.append(ord[0])  # pinned: it's the one ⏎ runs
		for i in range(1 + card_off, min(ord.size(), 1 + card_off + CARDS_SHOWN)):
			rows.append(ord[i])
		var otxt := "order: " + card_order + (" · project first" if selected != "" else "") + " · C-t"
		draw_string(mono, Vector2(W - 680, hy + 18), otxt, HORIZONTAL_ALIGNMENT_RIGHT, 330, 14, Color(1, 1, 1, 0.45))
	var shown := 0
	for p in rows:
		var first := shown == 0
		if shown == 1 and card_off > 0:
			draw_string(font, Vector2(30, y + 2), "↑ %d more above (scroll)" % card_off, HORIZONTAL_ALIGNMENT_LEFT, -1, 14, C_DIM)
			y += 18
		var card := Rect2(24, y, W - 190, 44)
		var dec: bool = p.status == "decoding"
		var stripe := (Color.from_hsv(fmod(hue + t * 0.5, 1.0), 0.6, 1.0) if dec else ink)
		_rbox(card, Color(0.11, 0.1, 0.18, 0.95) if first else Color(1, 1, 1, 0.04), 10, C_EDGE, 1)
		_rbox(Rect2(card.position, Vector2(5, card.size.y)), stripe, 3)
		if dec:
			_draw_decoding(p, card, first)
		else:
			var where := "new" if str(p.get("target", "new")) == "new" else _clip(str(_job(str(p.target)).get("title", "?")), 18)
			var sug := str(p.get("suggest", ""))
			var pw := _pill(card.position + Vector2(16, 8), "→ " + where, C_COVE, 13)
			if sug != "":  # the decoder thinks it's a reply; it still goes where you aimed
				pw += 8 + _pill(card.position + Vector2(16 + pw + 8, 8), "reply to %s? esc, tab to it, resend" % _clip(sug, 18), C_YOU, 13)
			var txt := str(p.instruction) + ("" if p.get("decoded", true) else "   (raw: " + ("accounts out of usage" if "usage" in str(p.get("why", "")) else "decoder failed") + ")")
			draw_string(font, card.position + Vector2(28 + pw, 29), txt, HORIZONTAL_ALIGNMENT_LEFT, card.size.x - pw - 420, 18, Color.WHITE)
			if first and p.status == "ready":
				var isb: bool = p.get("kind") == "build"
				_prompts(card.position + Vector2(card.size.x - 400, 9), [["⏎", "build" if isb else "research"],
					["⌘⏎", "research" if isb else "build"], ["esc", "drop"]], 15, card.end.x)
			_rbox(Rect2(card.position, Vector2(5, card.size.y)), C_BUILD if p.get("kind") == "build" else C_RUN, 3)
		y += 52
		shown += 1
	var below := pending.size() - 1 - card_off - CARDS_SHOWN
	if below > 0:
		draw_string(font, Vector2(30, y + 14), "↓ %d more cards (scroll here)" % below, HORIZONTAL_ALIGNMENT_LEFT, -1, 15, C_DIM)
		y += 26
	cards_rect = Rect2(0, y0, W, y - y0)
	layout_top = lerp(layout_top, y + 6.0, 0.25)  # slides, rather than jumps, as cards come and go

	# --- agent tiles (left) and the answer panel (right)
	var top := layout_top
	var left := Rect2(24, top, W * 0.5 - 36, H - top - 46)
	var right := Rect2(W * 0.5, top, W * 0.5 - 24, H - top - 46)
	_rbox(right, C_PANEL, 16, C_EDGE, 1)
	answer_rect = right
	var sj := _job(selected)
	var rj := _job(rd_job)
	if sj.is_empty() and not rj.is_empty():
		var rt := _fit("reading · " + str(rj.title), fbold, 20, right.size.x * 0.42)
		draw_string(fbold, right.position + Vector2(22, 36), rt, HORIZONTAL_ALIGNMENT_LEFT, -1, 20, Color(1, 0.85, 0.5))
		_prompts(right.position + Vector2(40 + fbold.get_string_size(rt, 0, -1, 20).x, 17),
			[["C-.", "pause" if not rd_paused else "resume"], ["C-,", "back"], ["tab", "pick one"]], 15, right.end.x - 10)
	elif sj.is_empty():
		draw_string(fbold, right.position + Vector2(22, 36), "no agent selected", HORIZONTAL_ALIGNMENT_LEFT, -1, 20, C_DIM)
		_prompts(right.position + Vector2(220, 17), [["tab", "pick one"], ["⌘J", "next new answer"]], 15, right.end.x - 10)
	else:
		var stc: Array = _state(sj)
		_rbox(Rect2(right.position + Vector2(0, 0), Vector2(right.size.x, 56)), Color(stc[0].r, stc[0].g, stc[0].b, 0.1), 16)
		var htitle := _fit(str(sj.title), fbold, 21, right.size.x * 0.5)
		draw_string(fbold, right.position + Vector2(22, 37), htitle, HORIZONTAL_ALIGNMENT_LEFT, -1, 21, Color.WHITE)
		var hx: float = right.position.x + 34 + fbold.get_string_size(htitle, 0, -1, 21).x
		hx += _pill(Vector2(hx, right.position.y + 15), str(sj.get("mode", "research")), C_BUILD if sj.get("mode") == "build" else C_RUN, 13) + 8
		_pill(Vector2(hx, right.position.y + 15), str(stc[1]), stc[0], 13, true)
	draw_line(right.position + Vector2(16, 56), Vector2(right.end.x - 16, right.position.y + 56), C_EDGE, 1.0)
	if rd_job != "" and rd_chunks.size() > 1:  # where the reader is, and its pace
		var frozen := _now() - last_key < 1.0 and _now() - send_t >= 3.0
		var st := "⏸ paused" if rd_paused else ("✎ waits while you type" if frozen and not rd_done else ("✓ read" if rd_done else "▶"))
		var prog := "%s  ¶ %d/%d · %d wpm" % [st, rd_i + 1, rd_chunks.size(), RD_WPM[rd_wpm_i]]
		draw_string(mono, Vector2(right.end.x - 400, right.position.y + 37), prog, HORIZONTAL_ALIGNMENT_RIGHT, 380, 15, Color(1, 1, 1, 0.5))
		var frac := float(rd_i + (0 if rd_done else 1) - clamp(rd_left / max(_dwell(rd_chunks[rd_i]), 0.01), 0.0, 1.0)) / rd_chunks.size()
		draw_line(right.position + Vector2(16, 56), right.position + Vector2(16 + (right.size.x - 32) * clamp(frac, 0.0, 1.0), 56), Color(1, 0.8, 0.4, 0.8), 2.0)

	bubble_pos.clear()
	tile_rects.clear()
	var TW := 300.0
	var TH := 104.0
	var cols: int = max(1, int((left.size.x + 14) / (TW + 14)))
	TW = (left.size.x - (cols - 1) * 14) / cols
	for i in jobs.size():
		var j: Dictionary = jobs[jobs.size() - 1 - i]  # newest first, so they stay visible
		var tr := Rect2(left.position + Vector2((i % cols) * (TW + 14), (i / cols) * (TH + 14)), Vector2(TW, TH))
		if tr.end.y > left.end.y:
			draw_string(font, Vector2(left.position.x, left.end.y + 20), "+%d more (tab)" % (jobs.size() - i), HORIZONTAL_ALIGNMENT_LEFT, -1, 15, C_DIM)
			break
		var hot: float = min(r, 30) / 30.0
		var ctr := tr.get_center() + Vector2(sin(motion_phase(t * (1.3 + hot * 4.0), 4.0) + i * 1.7), cos(motion_phase(t * (1.1 + hot * 3.0), 4.0) + i * 2.3)) * (2.0 + hot * 18.0)
		tile_rects[j.id] = tr
		bubble_pos[j.id] = ctr
		var busy: bool = j.status == "running" or (j.status == "cove" and j.get("cove") == "busy")
		var breathe: float = (0.025 if busy else 0.0) * sin(motion_phase(t * 4.0) + i) + hot * 0.06 * sin(motion_phase(t * (7.0 + i % 3)) + i)
		draw_set_transform(ctr, sin(motion_phase(t * (2.0 + hot * 5.0), 2.0) + i * 1.3) * (0.004 + hot * 0.05), Vector2.ONE * (1.0 + breathe))
		tr = Rect2(-tr.size / 2, tr.size)
		var stc: Array = _state(j)
		var col: Color = stc[0]
		var sel: bool = j.id == selected
		if sel:
			_glow(tr, col, 14, 0.8)
		_rbox(tr, Color(0.1, 0.11, 0.17, 0.96) if not sel else Color(0.14, 0.15, 0.24, 0.98), 14,
			Color(col.r, col.g, col.b, 0.9 if sel else 0.25), 2 if sel else 1)
		_rbox(Rect2(tr.position, Vector2(6, tr.size.y)), col, 3)
		var tw_max: float = TW - (100.0 if j.get("mode") == "build" else 50.0)
		draw_string(fbold, tr.position + Vector2(20, 31), _fit(str(j.title), fbold, 18, tw_max), HORIZONTAL_ALIGNMENT_LEFT, -1, 18, Color.WHITE)
		if j.get("mode") == "build":
			_pill(Vector2(tr.end.x - 70, tr.position.y + 10), "build", C_BUILD, 12)
		draw_circle(tr.position + Vector2(25, 52), 5, col)
		draw_string(font, tr.position + Vector2(38, 58), str(stc[1]), HORIZONTAL_ALIGNMENT_LEFT, TW - 50, 15, col)
		var prev := str(j.get("live", "")) if j.status == "cove" else str(j.get("answer", ""))
		prev = prev.replace("\n", " ").replace("**", "").replace("`", "").strip_edges()
		if prev != "":
			draw_string(mono, tr.position + Vector2(20, 86), _fit(prev, mono, 13, TW - 40), HORIZONTAL_ALIGNMENT_LEFT, -1, 13, Color(1, 1, 1, 0.45))
		if j.status == "running" or (j.status == "cove" and j.get("cove") == "busy"):
			var sweep: float = fmod(motion_phase(TAU * t * 0.7, 2.0) / TAU + i * 0.13, 1.0)
			_rbox(Rect2(tr.position + Vector2(10 + (TW - 80) * sweep, TH - 5), Vector2(60, 3)), col, 2)
		if (j.status == "done" and not _is_seen(j)) or (j.status == "cove" and j.get("cove") == "idle"):
			var pulse := 7.0 + 2.0 * sin(motion_phase(t * 6.0))
			draw_circle(Vector2(tr.end.x - 14, tr.position.y + 14), pulse, C_YOU)
		if j.id == home:
			draw_string(fbold, Vector2(tr.end.x - 34, tr.end.y - 12), "⌂", HORIZONTAL_ALIGNMENT_LEFT, -1, 20, C_COVE)
		draw_set_transform(Vector2.ZERO, 0.0, Vector2.ONE)
	if jobs.is_empty():
		draw_string(font, left.position + Vector2(8, 40), "no agents yet: type anything and hit ⏎", HORIZONTAL_ALIGNMENT_LEFT, -1, 20, C_DIM)

	# --- juice
	for rp in ripples:
		if rp.t < 0:
			continue
		var a: float = 1.0 - rp.t / 0.7
		var rr: int = min(r, 14)
		if rp.get("boom", false):
			draw_arc(rp.pos, 20 + rp.t * 2400, 0, TAU, 96, Color.from_hsv(rp.hue, 0.5, 1.0, a * 0.9), 10.0 * a + 2)
			for li in 24:  # speed lines
				var ang: float = TAU * li / 24.0 + float(rp.hue)
				var d0: float = 60 + rp.t * 1800
				draw_line(rp.pos + Vector2.from_angle(ang) * d0, rp.pos + Vector2.from_angle(ang) * (d0 + 140), Color(1, 1, 1, a * 0.7), 3.0)
			continue
		draw_arc(rp.pos, 6 + rp.t * (120 + rr * 18), 0, TAU, 40, Color.from_hsv(rp.hue, 0.8, 1.0, a * 0.6), 2.0 + rr * 0.15)
	for sk in sparks:
		var sa: float = 1.0 - sk.t / 0.9
		draw_rect(Rect2(sk.p, Vector2(4, 4)), Color.from_hsv(sk.h, 0.7, 1.0, sa))
	for pp in pops:
		var pa: float = 1.0 - pp.t / 1.4
		var pz: int = int(pp.size * (1.0 + 0.4 * min(pp.t * 6.0, 1.0)))
		draw_string(fbold, pp.pos + Vector2(0, -pp.t * 90.0), pp.text, HORIZONTAL_ALIGNMENT_LEFT, -1, pz, Color.from_hsv(pp.h, 0.8, 1.0, pa))

	# --- banners and footer
	var by := H - 84
	for b in [[alert != "" and not _daemon_down(), Color(0.55, 0.36, 0.06, 0.95), "no Claude account available: " + alert + "  (agent-profile list)"],
			[reload_err != "", Color(0.6, 0.12, 0.18, 0.95), reload_err],
			[str(voice.get("err", "")) != "" and not voice.get("on", false), Color(0.45, 0.2, 0.4, 0.95), "voice: " + str(voice.get("err", ""))],
			[_daemon_down(), Color(0.6, 0.12, 0.18, 0.95), "hyperdrived is not running: restarting it… (log: %s/hyperdrived.log)" % DIR]]:
		if b[0]:
			_rbox(Rect2(24, by, W - 48, 34), b[1], 10)
			draw_string(fbold, Vector2(40, by + 23), b[2], HORIZONTAL_ALIGNMENT_LEFT, W - 90, 15, Color.WHITE)
			by -= 40
	draw_line(Vector2(24, H - 46), Vector2(W - 24, H - 46), C_EDGE, 1.0)
	_prompts(Vector2(28, H - 36), [["tab", "select"], ["⌘J", "next answer"], ["⌘→ ⌘←", "good / bad"], ["⌘O", "to Cove"],
		["⌘P", "pull back"], ["⌘I", "bring in"], ["⌘D", "voice"], ["⌘M", "music"], ["⌘G", "games"], ["⌘H", "home"], ["⌘Z", "undo"], ["⌘⌫", "dismiss"], ["⌘F", "full"], ["⌘= ⌘-", "size"]], 14, W - 20)
	if help_on:
		_draw_help(W, H)
	if picker_on:
		_draw_picker(W, H)


func _picker_list() -> Array:
	if picker_q == "":
		return agents
	var out: Array = []
	for a in agents:
		if picker_q.to_lower() in (str(a.name) + " " + str(a.get("cwd", ""))).to_lower():
			out.append(a)
	return out


func _picker_key(e: InputEventKey) -> void:
	var k: Key = e.keycode
	var list := _picker_list()
	var n := list.size()
	if k == KEY_BACKSPACE and not e.meta_pressed:
		picker_q = picker_q.substr(0, max(0, picker_q.length() - 1))
		picker_i = 0
		return
	if e.unicode >= 32 and not e.meta_pressed and not e.ctrl_pressed:
		picker_q += char(e.unicode)
		picker_i = 0
		return
	if k == KEY_ESCAPE or (e.ctrl_pressed and k == KEY_G) or (e.meta_pressed and k == KEY_I):
		picker_on = false
	elif k == KEY_DOWN or (k == KEY_TAB and not e.shift_pressed) or (e.ctrl_pressed and k == KEY_N):
		picker_i = (picker_i + 1) % max(n, 1)
	elif k == KEY_UP or (k == KEY_TAB and e.shift_pressed) or (e.ctrl_pressed and k == KEY_P):
		picker_i = (picker_i - 1 + max(n, 1)) % max(n, 1)
	elif (k == KEY_ENTER or k == KEY_KP_ENTER) and n > 0:
		var a: Dictionary = list[clamp(picker_i, 0, n - 1)]
		_send({"kind": "adopt", "sid": a.sid, "pane": a.pane, "name": a.name, "cwd": a.cwd,
			"cove_session": a.get("cove_session", ""), "agent": a.get("agent", "claude")})
		picker_on = false
		_pop("← " + str(a.name).substr(0, 24), 40)
		flash = 0.7
		for i in 5:
			_spawn_shog(i == 0)


func _draw_picker(W: float, H: float) -> void:
	var r := Rect2(W * 0.12, H * 0.1, W * 0.76, H * 0.8)
	draw_rect(r, Color(0.03, 0.04, 0.1, 0.97))
	draw_rect(r, Color(0.35, 0.7, 1.0), false, 3.0)
	draw_string(font, r.position + Vector2(30, 50), "BRING IN A COVE AGENT", HORIZONTAL_ALIGNMENT_LEFT, -1, 32, Color(0.5, 0.8, 1.0))
	draw_string(font, r.position + Vector2(30, 82), "type to filter   ·   ↑↓ / tab pick   ·   ⏎ bring it in (it keeps running in the Cove; a sleeping one wakes)   ·   esc close",
		HORIZONTAL_ALIGNMENT_LEFT, r.size.x - 60, 17, Color(1, 1, 1, 0.6))
	var list := _picker_list()
	var q := "filter: " + picker_q + "▏" if picker_q != "" else "filter: type a name"
	draw_string(mono, r.position + Vector2(r.size.x - 420, 50), q, HORIZONTAL_ALIGNMENT_LEFT, 390, 20,
		Color(1, 0.85, 0.4) if picker_q != "" else Color(1, 1, 1, 0.35))
	if agents.is_empty():
		draw_string(font, r.position + Vector2(30, 140), "looking for agents in the Cove…", HORIZONTAL_ALIGNMENT_LEFT, -1, 22, Color(1, 1, 1, 0.5))
		return
	if list.is_empty():
		draw_string(font, r.position + Vector2(30, 140), "nothing matches \"%s\" (⌫ to widen)" % picker_q, HORIZONTAL_ALIGNMENT_LEFT, -1, 22, Color(1, 1, 1, 0.5))
		return
	var agents := list
	var rows := int((r.size.y - 130) / 40)
	var first: int = clamp(picker_i - rows / 2, 0, max(0, agents.size() - rows))
	var y := r.position.y + 130
	for i in range(first, min(agents.size(), first + rows)):
		var a: Dictionary = agents[i]
		if i == picker_i:
			draw_rect(Rect2(r.position.x + 16, y - 28, r.size.x - 32, 38), Color(0.35, 0.7, 1.0, 0.3))
		var st := str(a.get("status", ""))
		var dot := Color(1, 0.3, 0.6) if st == "idle" else (Color(0.45, 0.45, 0.55) if st == "asleep" else Color(0.5, 0.9, 1.0))
		draw_circle(Vector2(r.position.x + 36, y - 9), 8, dot)
		draw_string(font, Vector2(r.position.x + 56, y), str(a.name), HORIZONTAL_ALIGNMENT_LEFT, r.size.x * 0.5, 21,
			Color(1, 1, 1, 0.55) if st == "asleep" else Color.WHITE)
		draw_string(font, Vector2(r.position.x + r.size.x * 0.58, y), "%s  ·  %s  ·  %s" % [str(a.get("agent", "claude")), "sleeping" if st == "asleep" else st, str(a.cwd).get_file()],
			HORIZONTAL_ALIGNMENT_LEFT, r.size.x * 0.4, 17, Color(1, 1, 1, 0.55))
		y += 40


func _sync_voice() -> void:
	# at home the voice-training helper listens; elsewhere the daemon's dictation
	var away: bool = voice_want and not (voice_home != null and voice_home.active())
	if away != bool(voice.get("on", false)):
		_send({"kind": "voice", "on": away})
		voice["on"] = away


func _home_phrase(r: Dictionary) -> void:
	# A judged phrase from the helper. It only ever goes into the line it was
	# spoken over (never sent: ⏎ is yours); if that line has gone, it waits in
	# the kill ring for C-y.
	var text := str(r.text)
	if music and (bool(r.pass) or bool(r.near)):
		music.add_sample(str(r.wav), float(r.f0), bool(r.pass))
	if music:
		music.touch()
	var why := ""
	var rs: Array = r.get("reasons", [])
	if not rs.is_empty():
		why = str(rs[0])
	if int(r.gen) != line_gen:  # its line is gone (or unknown): hold it, never guess
		kill_ring = text
		_pop("voice held · C-y puts it in", 34)
		return
	if bool(r.pass) or bool(r.near):
		if not line_locked:
			line_locked = true
			line_target = _target_now()
		_set_input((input.strip_edges() + " " + text).strip_edges())
		if bool(r.pass):
			_pop("✓ %d Hz" % int(r.f0), 40)
			energy = min(energy + 3.0, 45.0)
		else:
			_pop("~ %d Hz · %s" % [int(r.f0), why], 34)
	else:
		kill_ring = text
		_pop("✗ %s · C-y puts it in anyway" % (why if why != "" else "%d Hz" % int(r.f0)), 34)


func _voice_phrase(text: String) -> void:
	if music:
		music.touch()
	# A spoken phrase: mid-line it joins the line (speech refines what you're
	# typing); on an empty line it goes out as its own prompt.
	if input.strip_edges() != "":
		_set_input(input.strip_edges() + " " + text)
		line_locked = true
		_pop("+ voice", 40)
	else:
		line_locked = true
		line_target = _target_now()
		_set_input(text)
		_pop("voice → the line (⏎ sends)", 40)
		energy = min(energy + 4.0, 45.0)


func _autorun(build: bool) -> void:
	# ⏎ (or ⌘⏎) while the top card is still decoding: run it the moment it's
	# ready. Only the top card: never one further down.
	var p := _top()
	if p.is_empty() or p.status != "decoding" or auto_sent.has(p.pid):
		return
	auto_sent[p.pid] = true
	_send({"kind": "autorun", "pid": p.pid, "flip": build})
	_pop("▶ RUNS WHEN READY" + (" (FLIPPED)" if build else ""), 40)
	_burst()


func _draw_decoding(p: Dictionary, card: Rect2, first: bool) -> void:
	# The wait made visible: the raw text scrambles toward the answer, a shimmer
	# sweeps the card, a clock counts up, and the shoggoth thinks.
	if not decode_t.has(p.pid):
		decode_t[p.pid] = _now()
	var el: float = _now() - float(decode_t[p.pid])
	var sweep: float = fmod(motion_phase(TAU * el * 0.8, 2.0) / TAU, 1.0)
	draw_rect(Rect2(card.position + Vector2(card.size.x * sweep - 80, 0), Vector2(160, card.size.y)),
		Color.from_hsv(fmod(hue + 0.4, 1.0), 0.6, 1.0, 0.18))
	var raw := str(p.raw)
	var glyphs := "#%&@*+=?!$<>/\\|~^"
	var out := ""
	var settle: int = int(el * 14.0)  # characters settle left to right as time passes
	for i in raw.length():
		if i < settle or raw[i] == " " or randf() < 0.55:
			out += raw[i]
		else:
			out += glyphs[randi() % glyphs.length()]
	var auto := auto_sent.has(p.pid)
	var tag := "▶ runs as soon as it's decoded" if auto else "⏎ now = run it when ready"
	draw_string(font, card.position + Vector2(12, 27), "decoding %.1fs  " % el + out, HORIZONTAL_ALIGNMENT_LEFT, card.size.x - 380, 18,
		Color.from_hsv(fmod(hue + el * 0.3, 1.0), 0.3, 1.0))
	if first:
		draw_string(font, card.position + Vector2(card.size.x - 360, 27), tag, HORIZONTAL_ALIGNMENT_LEFT, -1, 17,
			Color(0.6, 1.0, 0.7) if auto else Color(1, 1, 1, 0.85))
	var dots := int(el * 6.0) % 12
	for i in 12:
		draw_circle(card.end + Vector2(-20 - i * 9, -6), 2.5, Color(1, 1, 1, 0.9 if i == dots else 0.2))


# --- the window remembers where it was, and reloads itself when its code changes
const WIN_FILE := DIR + "/window.json"

func _save_window(force: bool) -> void:
	var w := get_window()
	var d := {"screen": w.current_screen, "pos": [w.position.x, w.position.y], "size": [w.size.x, w.size.y],
		"full": w.mode == Window.MODE_FULLSCREEN, "top": w.always_on_top, "input": input, "selected": selected, "home": home, "music": music_on, "spotify": spotify_mode, "sampling": sampling, "order": card_order, "games": games_mode}
	var js := JSON.stringify(d)
	if js == win_saved and not force:
		return
	win_saved = js
	var f := FileAccess.open(WIN_FILE, FileAccess.WRITE)
	if f:
		f.store_string(js)


func _restore_window() -> bool:
	var d = JSON.parse_string(FileAccess.get_file_as_string(WIN_FILE)) if FileAccess.file_exists(WIN_FILE) else null
	if typeof(d) != TYPE_DICTIONARY:
		return false
	var w := get_window()
	var scr: int = clamp(int(d.get("screen", 0)), 0, DisplayServer.get_screen_count() - 1)
	w.current_screen = scr
	var sz: Array = d.get("size", [1500, 920])
	var ps: Array = d.get("pos", [0, 0])
	w.size = Vector2i(int(sz[0]), int(sz[1]))
	w.position = Vector2i(int(ps[0]), int(ps[1]))
	w.always_on_top = bool(d.get("top", true))
	_set_input(str(d.get("input", "")))
	selected = str(d.get("selected", ""))
	home = str(d.get("home", ""))
	spotify_mode = str(d.get("spotify", spotify_mode))
	music_on = bool(d.get("music", false)) and spotify_mode != "match"
	sampling = bool(d.get("sampling", true))
	card_order = "decoded" if str(d.get("order", "typed")) == "decoded" else "typed"
	games_mode = str(d.get("games", "all"))
	if bool(d.get("full", false)):
		w.mode = Window.MODE_FULLSCREEN
	return true


const SCRIPTS := ["Hyperdrive.gd", "Music.gd", "Voice.gd", "Games.gd"]


func _scripts_mtime() -> int:
	var m := 0
	for f in SCRIPTS:
		m = max(m, FileAccess.get_modified_time(ProjectSettings.globalize_path("res://" + f)))
	return m


func _check_reload() -> void:
	var m := _scripts_mtime()
	if m == script_mtime:
		return
	script_mtime = m
	for f in SCRIPTS:  # every script must parse, or the old window stays up
		var out: Array = []
		var code := OS.execute(OS.get_executable_path(), ["--headless", "--path", ProjectSettings.globalize_path("res://"),
			"--check-only", "--script", ProjectSettings.globalize_path("res://" + f)], out, true)
		var outtxt := "\n".join(out)
		if code != 0 or "ERROR" in outtxt:
			reload_err = "not reloading: %s has an error (see /tmp/cove-hyperdrive-window.log)" % f
			printerr(outtxt)
			return
	reload_err = ""
	_save_window(true)
	OS.create_process("/bin/sh", [ProjectSettings.globalize_path("res://run.sh")])
	get_tree().quit()


func _hint() -> Array:
	# What the keys do right now, as [key, label] pairs drawn as keycaps.
	var tid := _target()
	if input != "" or not images.is_empty():
		var to := "a new agent" if tid == "" else _clip(str(_job(tid).get("title", "?")), 24)
		return [["⏎", "send to " + to], ["esc", "clear"], ["C-k C-w", "kill"], ["C-a C-e", "ends"]]
	var p := _top_ready()
	if p.is_empty() and not pending.is_empty() and _top().status == "ready":
		return [["", "a new card on top…"], ["", "⏎ in a moment"]]
	if p.is_empty() and not pending.is_empty():
		return [["", "decoding…"], ["⏎", "run it the moment it's ready"], ["⌘⏎", "run it flipped"], ["", "keep typing the next thing"]]
	if not p.is_empty():
		if p.get("kind") == "build":
			return [["⏎", "build it (edits files, runs things)"], ["⌘⏎", "just research"], ["esc", "drop it"]]
		return [["⏎", "research it"], ["⌘⏎", "build it for real"], ["esc", "drop it"]]
	var j := _job(selected)
	if not j.is_empty():
		match str(j.status):
			"done":
				return [["⌘→", "good"], ["⌘←", "bad, retry"], ["", "type to reply"], ["⌘O", "to Cove"], ["⌘H", "make home"], ["⌘⌫", "dismiss"]]
			"queued", "running":
				return [["", "working…"], ["", "type to queue a reply"], ["⌘O", "to Cove after this turn"], ["tab", "next"]]
			"cove":
				if j.get("pull", false):
					return [["", "pulling it back as soon as it's idle…"]]
				if j.get("cove") == "busy":
					return [["", "cooking in the Cove"], ["", "type to talk to it"], ["⌘P", "pull back when done"], ["⌘H", "make home"]]
				return [["", "waiting in the Cove"], ["", "type to reply"], ["⌘P", "pull it back"], ["⌘H", "make home"]]
			"error":
				return [["", "failed"], ["", "type to retry"], ["⌘⌫", "dismiss"]]
	var n_new := 0
	for x in jobs:
		if x.status == "done" and not _is_seen(x):
			n_new += 1
	if n_new > 0:
		return [["⌘J", "jump to %d new answer%s" % [n_new, "" if n_new == 1 else "s"]], ["tab", "walk the agents"]]
	var idle := _now() - last_key
	var nudges := [[["", "what's next? dump a thought and"], ["⏎", ""]],
		[["", "type faster: more speed, more shoggoths, MACH 1"]],
		[["", "%d agents running: start another while they cook" % running]],
		[["tab", "check on your agents"]],
		[["⌘⏎", "on a card builds for real: edits files, runs tests"]],
		[["⌘I", "bring in any Claude running in the Cove"]],
		[["⌘H", "pin an agent as home: un-targeted messages go to it"]],
		[["⌘D", "talk instead of (or while) typing"]]]
	return nudges[int(idle / 6.0) % nudges.size()]


func _target() -> String:
	# Where the line being typed goes: fixed when its first key landed.
	if line_locked:
		return line_target if line_target == "" or not _job(line_target).is_empty() else ""
	return _target_now()


func _target_now() -> String:
	# The selected agent, else the pinned home agent, else a new one.
	if selected != "":
		return selected
	if home != "" and not _job(home).is_empty():
		return home
	return ""


func _heat() -> int:
	# How hard everything goes: this second's typing, or the momentum left over.
	return max(_rate(), int(energy))


func _boom() -> void:
	ripples.append({"pos": caret, "t": 0.0, "hue": hue, "boom": true})
	shake = 16.0
	flash = 1.0


func _draw_help(W: float, H: float) -> void:
	var r := Rect2(W * 0.08, H * 0.08, W * 0.84, H * 0.84)
	draw_rect(r, Color(0.04, 0.02, 0.1, 0.97))
	draw_rect(r, Color.from_hsv(hue, 0.7, 1.0), false, 3.0)
	draw_string(font, r.position + Vector2(30, 52), "HYPERDRIVE KEYS", HORIZONTAL_ALIGNMENT_LEFT, -1, 34, Color.from_hsv(hue, 0.55, 1.0))
	var rows := [
		["⏎", "send what you typed (to the selected bubble, or a new agent)"],
		["⏎ on empty", "run the top card as decoded: orange = build (edits, runs), blue = research"],
		["⌘⏎", "run the top card the other way (build ↔ research)"],
		["esc", "clear the line / drop the top card / deselect"],
		["tab  ⇧tab", "select next / previous bubble       C-n C-p too"],
		["⌘J", "jump to the next new answer"],
		["⌘→  ⌘←", "good / bad (bad = it tries again another way)"],
		["⌘O", "hand the selected bubble to a Cove termling (same conversation)"],
		["⌘P", "pull it back from the Cove once it's idle"],
		["⌘I", "bring in any Claude already running in the Cove"],
		["⌘H", "pin the selected agent as home: lines typed with nothing selected go to it"],
		["⌘⌫", "dismiss the selected bubble (stops its agent)"],
		["⌘G", "beat lane on or off: with Spotify playing, tabs ride the song's beats and any key taps them"],
		["C-t", "card order: the order you typed them, or the order they finished decoding (the top card, which ⏎ runs, never moves under you)"],
		["C-.  C-,", "reader: pause / back a paragraph (answers step through on their own; they wait while you type)"],
		["C-l  C-r  C-= C--", "reader: newest unread · replay what you missed · faster / slower"],
		["⌘⇧S", "Spotify: learn segment BPM, match songs and pulse the audio as you type, off"],
		["⌘⇧M", "your voice in the music on/off: grains of your passing takes, in key, on the beat"],
		["⌘M", "music on/off: layers build as you type faster, keys play notes (one per 16th), sends drop, keep it up and it shifts up a gear"],
		["⌘D (home)", "voice training: always listening, no key to hold; a phrase that passes goes in the line, a near miss goes in marked, a miss waits for C-y. ⏎ still sends"],
		["⌘D", "voice on/off: talk while you type; a pause ends a phrase, which joins your line or goes out as a prompt"],
		["⌘Z", "take back the last card you ran (within 30 s); the card comes back"],
		["⌘↑ ⌘↓", "scroll the answer"],
		["⌘C ⌘X ⌘V", "copy line-or-answer / cut / paste text or an image"],
		["C-a C-e C-b C-f", "start / end / back / forward"],
		["C-k C-u C-w C-y", "kill to end / to start / word / yank"],
		["⌘F  ⌘T", "fullscreen / float on top"],
		["⌘= ⌘- ⌘0", "bigger / smaller / reset size"],
		["⌘[ ⌘]", "move to the previous / next screen"],
		["⌘S  ⌘Q", "screenshot / quit"],
	]
	var y := r.position.y + 100
	for row in rows:
		draw_string(font, Vector2(r.position.x + 40, y), row[0], HORIZONTAL_ALIGNMENT_LEFT, -1, 21, Color.from_hsv(hue, 0.5, 1.0))
		draw_string(font, Vector2(r.position.x + 290, y), row[1], HORIZONTAL_ALIGNMENT_LEFT, r.size.x - 320, 20, Color(1, 1, 1, 0.9))
		y += 32
	draw_string(font, Vector2(r.position.x + 40, r.end.y - 24), "any key closes this", HORIZONTAL_ALIGNMENT_LEFT, -1, 16, Color(1, 1, 1, 0.5))


func _clip(s: String, n: int) -> String:
	return s if s.length() <= n else s.substr(0, n - 1) + "…"


# --- reader: answers step through themselves, a paragraph at a time ------------
# From the research: smooth scrolling distracts more than discrete steps, and
# taking away the look-back costs comprehension, so the panel holds one
# paragraph at a fixed eye-line for a reading-time dwell, keeps the last one
# above it, freezes while you type (you can't read and compose at once), and
# brings back anything you typed through. With nothing selected it reads the
# unread answers to you, oldest first, without ever changing where typing goes.
const RD_WPM := [180, 250, 320, 400]
var rd_wpm_i := 1
var rd_job := ""             # whose answer the panel is reading
var rd_auto := false         # reading the unread feed (nothing selected)
var rd_text := ""
var rd_chunks: PackedStringArray = []
var rd_i := 0
var rd_left := 0.0           # dwell left on this paragraph
var rd_hit := false          # typing interrupted this paragraph
var rd_done := false         # at the end, nothing missed (or replayed twice)
var rd_paused := false
var rd_hold_until := 0.0     # a manual scroll holds the reader still for a while
var rd_seen := {}            # job id -> {paragraph index: true}
var rd_replays := {}         # job id -> times the missed paragraphs came round again
var rd_read := {}            # job id -> the text already read to the end (feed)
var rd_place := false        # find the eye-line once the new text is laid out
var rd_scroll := -1.0
var rd_dwell := 1.0           # this paragraph's full dwell, for the fill bar
var rd_typed := 0.0           # seconds of it spent typing
var rd_mark := ""             # job:paragraph the two above belong to
var rd_py := Vector2(-1, -1)  # the current paragraph's top and bottom in the answer's text
var rd_slow := false
var follow_end := false       # glide the answer to its newest text once it's laid out          # typing right now: the reader is slowed, not stopped
var send_t := -10.0


func _reader_text(j: Dictionary) -> String:
	if j.is_empty():
		return ""
	if j.get("status") == "cove" and str(j.get("live", "")) != "":
		return str(j.live)
	var h: Array = j.get("history", [])
	for i in range(h.size() - 1, -1, -1):
		if h[i].role != "you":
			return str(h[i].text)
		break  # the newest entry is a question still waiting for its answer
	return ""


func _chunks(t: String) -> PackedStringArray:
	var out := PackedStringArray()
	var cur := ""
	var code := false
	for line in t.split("\n"):
		if line.strip_edges().begins_with("```"):
			code = not code
			cur += line + "\n"
			if not code:
				out.append(cur.rstrip("\n"))
				cur = ""
			continue
		if not code and line.strip_edges() == "":
			if cur.strip_edges() != "":
				out.append(cur.rstrip("\n"))
			cur = ""
			continue
		cur += line + "\n"
		# a long list or paragraph is cut at a line end, about 60 words a step
		if not code and cur.split(" ", false).size() > 60:
			out.append(cur.rstrip("\n"))
			cur = ""
	if cur.strip_edges() != "":
		out.append(cur.rstrip("\n"))
	return out


func _dwell(c: String) -> float:
	var words := c.split(" ", false).size()
	var d: float = clamp(0.3 + words / (RD_WPM[rd_wpm_i] / 60.0), 1.5, 8.0)
	if c.begins_with("```"):
		return d * 1.5
	return d * (1.3 if _re_hl_any.search(c) != null else 0.8)


func _reader_open(id: String) -> void:
	rd_job = id
	rd_auto = selected == ""
	rd_text = _reader_text(_job(id))
	rd_chunks = _chunks(rd_text)
	rd_done = false
	rd_hit = false
	var s: Dictionary = rd_seen.get(id, {})
	rd_i = 0
	while rd_i < rd_chunks.size() and s.has(rd_i):
		rd_i += 1
	if rd_i >= rd_chunks.size():  # read already: show the end, still, with C-, to go back
		rd_i = max(0, rd_chunks.size() - 1)
		rd_done = true
	rd_left = _dwell(rd_chunks[rd_i]) if rd_chunks.size() > 0 else 0.0
	_show_answer()


func _reader_feed_pick() -> String:
	if rd_auto and rd_job != "" and not rd_done and not _job(rd_job).is_empty():
		return rd_job
	var best := {}
	for x in jobs:
		if x.status in ["done", "cove"] and not _is_seen(x):
			var t := _reader_text(x)
			if t != "" and str(rd_read.get(x.id, "")) != t and (best.is_empty() or float(x.updated) < float(best.updated)):
				best = x
	return "" if best.is_empty() else str(best.id)


func _reader_tick(dt: float) -> void:
	var want := selected if selected != "" else _reader_feed_pick()
	if want != rd_job:
		_reader_open(want)
	if rd_job == "":
		return
	# the answer grew (a Cove agent kept going) or was replaced
	var t := _reader_text(_job(rd_job))
	if t != rd_text:
		var grew := rd_text != "" and t.begins_with(rd_text)
		var old_n := rd_chunks.size()
		rd_text = t
		rd_chunks = _chunks(t)
		if not grew:
			rd_seen.erase(rd_job)
			rd_replays.erase(rd_job)
			rd_i = 0
			rd_done = false
		elif rd_done and rd_chunks.size() > old_n:
			rd_i = old_n - 1 if old_n > 0 else 0
			rd_done = false
		rd_i = clamp(rd_i, 0, max(0, rd_chunks.size() - 1))
		rd_left = _dwell(rd_chunks[rd_i]) if rd_chunks.size() > 0 else 0.0
		_show_answer()
	if rd_paused or rd_done or rd_chunks.is_empty():
		return
	var now := _now()
	if now < rd_hold_until:
		return
	var mark := "%s:%d" % [rd_job, rd_i]
	if mark != rd_mark:
		rd_mark = mark
		rd_dwell = max(rd_left, 0.1)
		rd_typed = 0.0
	# Typing slows the reader instead of stopping it: someone who never stops
	# typing still gets the answer moving past. A paragraph typed through
	# almost entirely counts as missed and comes round again at the end.
	var after_send := now - send_t < 3.0   # ⏎ is a breakpoint: full speed a moment
	rd_slow = not after_send and now - last_key < 1.0
	if rd_slow:
		rd_typed += dt
	rd_hit = rd_typed > 0.85 * rd_dwell / 0.55
	rd_left -= dt * (0.55 if rd_slow else 1.0)
	if rd_left > 0.0:
		return
	if not rd_hit:
		if not rd_seen.has(rd_job):
			rd_seen[rd_job] = {}
		rd_seen[rd_job][rd_i] = true
	_reader_step(1)


func _reader_step(d: int) -> void:
	var n := rd_chunks.size()
	if n == 0:
		return
	var s: Dictionary = rd_seen.get(rd_job, {})
	if d < 0:
		rd_i = max(0, rd_i - 1)
		rd_done = false
	elif rd_i + 1 < n:
		rd_i += 1
	else:
		var miss := -1
		for i in n:
			if not s.has(i):
				miss = i
				break
		var reps := int(rd_replays.get(rd_job, 0))
		if miss >= 0 and reps < 2:
			rd_replays[rd_job] = reps + 1
			rd_i = miss
			_pop("↺ what you missed", 30)
		else:
			rd_done = true
			if rd_auto:  # finished: the feed moves on to the next unread answer
				var j := _job(rd_job)
				rd_read[rd_job] = rd_text
				if not j.is_empty():
					seen[rd_job] = j.updated
			_show_answer()
			return
	rd_hit = false
	rd_left = _dwell(rd_chunks[rd_i])
	_show_answer()


func _reader_render() -> String:
	# the answer being read: done paragraphs dim, the current one marked and
	# lit, the ones to come faint (there to read ahead, not to compete)
	var o := ""
	var s: Dictionary = rd_seen.get(rd_job, {})
	for i in rd_chunks.size():
		var body := _md(rd_chunks[i])
		if i == rd_i and not rd_done:
			o += "[bgcolor=#1b2340][color=#ffcc66]▸[/color] " + body + "[/bgcolor]\n\n"
		elif i == rd_i:
			o += "[color=#ffcc66]▸[/color] " + body + "\n\n"
		elif i < rd_i or s.has(i):
			o += "[color=#ffffffb0]" + body + "[/color]\n\n"
		else:
			o += "[color=#ffffff70]" + body + "[/color]\n\n"
	rd_place = true
	return o


func _reader_place(dt: float) -> void:
	var sb := answer.get_v_scroll_bar()
	if follow_end and answer.is_finished():
		follow_end = false
		if _now() >= rd_hold_until:
			rd_scroll = max(0.0, sb.max_value - answer.size.y)
	if rd_place and answer.is_finished():
		rd_place = false
		var pt := answer.get_parsed_text()
		var at := pt.find("▸")
		rd_py = Vector2(-1, -1)
		if at >= 0:
			rd_scroll = max(0.0, answer.get_line_offset(answer.get_character_line(at)) - answer.size.y * 0.28)
			var end := pt.find("\n\n", at)
			var last_line := answer.get_character_line(end if end > at else pt.length() - 1)
			rd_py = Vector2(answer.get_line_offset(answer.get_character_line(at)),
				answer.get_line_offset(last_line) + 30.0)
	if rd_scroll >= 0.0:  # glide there (ease-out, ~180 ms), then stay still
		sb.value = lerp(sb.value, rd_scroll, 1.0 - exp(-dt / 0.06))
		if absf(sb.value - rd_scroll) < 1.0:
			sb.value = rd_scroll
			rd_scroll = -1.0


func _reader_key(k: Key) -> bool:
	match k:
		KEY_PERIOD:
			rd_paused = not rd_paused
			_pop("⏸ reading paused" if rd_paused else "▶ reading", 30)
		KEY_COMMA:
			_reader_step(-1)
		KEY_L:  # jump to the newest unread paragraph
			var s: Dictionary = rd_seen.get(rd_job, {})
			for i in range(rd_chunks.size() - 1, -1, -1):
				if not s.has(i):
					rd_i = i
					break
			rd_done = false
			rd_left = _dwell(rd_chunks[rd_i]) if rd_chunks.size() > 0 else 0.0
			_show_answer()
		KEY_R:  # the missed ones again, now
			rd_replays[rd_job] = 0
			rd_i = rd_chunks.size() - 1
			_reader_step(1)
		KEY_EQUAL:
			rd_wpm_i = min(rd_wpm_i + 1, RD_WPM.size() - 1)
			_pop("%d wpm" % RD_WPM[rd_wpm_i], 30)
		KEY_MINUS:
			rd_wpm_i = max(rd_wpm_i - 1, 0)
			_pop("%d wpm" % RD_WPM[rd_wpm_i], 30)
		_:
			return false
	return true


# Sparse highlighting (signalling helps what's marked and costs what isn't, so
# only outcomes, problems, open questions, numbers and paths get colour).
var _re_hl_good := RegEx.create_from_string("(?i)\\b(fixed|done|passes|passed|works|merged|pushed|published|landed)\\b")
var _re_hl_bad := RegEx.create_from_string("(?i)\\b(fail|failed|fails|failing|error|errors|broken|blocked|crash|crashed|crashes|missing|wrong)\\b")
var _re_hl_warn := RegEx.create_from_string("\\b(needs?|todo|TODO|warning|can't|won't|cannot|unsure|untested|haven't)\\b")
var _re_hl_num := RegEx.create_from_string("\\b(\\d+(?:\\.\\d+)?(?:\\s?(?:%|ms\\b|s\\b|MB\\b|GB\\b|KB\\b|×|x\\b|wpm\\b|bpm\\b|Hz\\b|kHz\\b|dB\\b|min\\b|h\\b)))")
var _re_hl_path := RegEx.create_from_string("(?<![\\w/=#])((?:~|\\.{1,2})?/?[\\w.-]+/[\\w./-]*\\.\\w+(?::\\d+)?|[\\w-]+\\.(?:py|gd|md|json|ts|js|rs|lean|sh|toml|yaml|yml|swift|c|h)(?::\\d+)?)\\b")
var _re_hl_q := RegEx.create_from_string("(?m)^(.*\\?)[ \\t]*$")
var _re_hl_any := RegEx.create_from_string("(?i)\\b(fixed|done|passe[sd]|works|fail\\w*|error|broken|blocked|needs?|todo|can't|won't)\\b|\\d+\\s?%|\\?\\s*$")


func _hl_prose(t: String) -> String:
	t = _re_hl_num.sub(t, "[color=#ffb070]$1[/color]", true)
	t = _re_hl_path.sub(t, "[color=#9fe0ff]$1[/color]", true)
	t = _re_hl_good.sub(t, "[color=#7dff9b]$1[/color]", true)
	t = _re_hl_bad.sub(t, "[color=#ff7a8a]$1[/color]", true)
	t = _re_hl_warn.sub(t, "[color=#ffcc66]$1[/color]", true)
	t = _re_hl_q.sub(t, "[color=#ffcc66]▌[/color]$1", true)
	return t


func _draw_voice_ribbon(W: float, H: float, t: float) -> void:
	# Your voice while you talk: height is pitch against your targets (lines at
	# pass and target), warmth is resonance, thickness is loudness. Inside the
	# pass band it only glows; below it, it sags. It fades as your pass rate
	# climbs (feedback you always see builds dependence); the after-take bloom stays.
	if voice_home == null or (voice_home.alpha < 0.02 and voice_home.flash <= 0.0):
		return
	var tg := float(voice_home.targets.target_f0)
	var ps := float(voice_home.targets.pass_f0)
	var base := H * 0.72
	var px_st := H * 0.035  # pixels per semitone
	var fade: float = 1.0 - 0.7 * clamp((voice_home.pass_rate - 0.5) / 0.4, 0.0, 1.0)
	var a: float = voice_home.alpha * fade
	var y_pass := base - 12.0 * log(ps / tg) / log(2.0) * px_st
	draw_line(Vector2(0, base), Vector2(W, base), Color(1.0, 0.8, 0.45, 0.25 * a), 1.0)
	draw_line(Vector2(0, y_pass), Vector2(W, y_pass), Color(1.0, 1.0, 1.0, 0.18 * a), 1.0)
	draw_string(mono, Vector2(10, base - 6), "%d Hz" % int(tg), HORIZONTAL_ALIGNMENT_LEFT, -1, 13, Color(1, 0.8, 0.45, 0.5 * a))
	draw_string(mono, Vector2(10, y_pass + 16), "%d" % int(ps), HORIZONTAL_ALIGNMENT_LEFT, -1, 13, Color(1, 1, 1, 0.4 * a))
	var f0: float = voice_home.f0
	if f0 > 0.0:
		var e: float = clamp(12.0 * log(f0 / tg) / log(2.0), -6.0, 3.0)
		var y := base - e * px_st
		var ok := f0 >= ps
		var warm: float = clamp((voice_home.df - float(voice_home.targets.pass_df) + 80.0) / 120.0, 0.0, 1.0) if voice_home.df > 0.0 else 0.5
		var col := Color(0.45, 0.7, 1.0).lerp(Color(1.0, 0.55, 0.75), warm)
		var amp: float = 6.0 + clamp(20.0 * log(max(voice_home.rms, 0.0005) / 0.0005) / log(10.0), 0.0, 60.0) * 0.5
		var pts := PackedVector2Array()
		for xi in 61:
			var xx: float = W * xi / 60.0
			pts.append(Vector2(xx, y + sin(xx * 0.012 + motion_phase(t * 5.0, 2.0)) * amp * (1.0 if ok else 0.6) + (0.0 if ok else sin(xx * 0.004) * 8.0)))
		if ok:  # in the band: a calm glow under it
			draw_polyline(pts, Color(col.r, col.g, col.b, 0.12 * a), 18.0, true)
		draw_polyline(pts, Color(col.r, col.g, col.b, 0.75 * a), 3.0, true)
	if voice_home.flash > 0.0:  # after a take: bloom on a pass, dim with the number on a miss
		var k: float = voice_home.flash / 1.5
		var c := Color(0.5, 1.0, 0.6) if voice_home.flash_pass else Color(1.0, 0.6, 0.4)
		draw_string(fbold, Vector2(W * 0.5 - 120, base - 30), voice_home.flash_text, HORIZONTAL_ALIGNMENT_CENTER, 240, 28, Color(c.r, c.g, c.b, k))
		if voice_home.flash_pass:
			draw_rect(Rect2(0, base - 60 * k, W, 120 * k), Color(c.r, c.g, c.b, 0.05 * k))


func _draw_reader_bar(t: float) -> void:
	# The pacer: a bar beside the paragraph being read, filling as its time runs
	# out, with a glowing head. Blue and slower while you type; it never stops.
	if rd_job == "" or rd_done or rd_paused or rd_py.x < 0.0 or rd_chunks.is_empty():
		return
	var sb := answer.get_v_scroll_bar()
	var top := answer.position.y
	var bot := answer.position.y + answer.size.y
	var y0: float = clamp(top + rd_py.x - sb.value, top, bot)
	var y1: float = clamp(top + rd_py.y - sb.value, top, bot)
	if y1 - y0 < 8.0:
		return
	var x := answer.position.x - 16.0
	var frac: float = clamp(1.0 - rd_left / max(rd_dwell, 0.1), 0.0, 1.0)
	var col := Color("#6cb6ff") if rd_slow else Color("#ffcc66")
	draw_line(Vector2(x, y0), Vector2(x, y1), Color(col, 0.18), 4.0)
	var yh := lerpf(y0, y1, frac)
	draw_line(Vector2(x, y0), Vector2(x, yh), col, 4.0)
	var pulse := 0.5 + 0.5 * sin(motion_phase(t * (5.0 if rd_slow else 9.0)))
	draw_circle(Vector2(x, yh), 6.0 + 3.0 * pulse, Color(col, 0.25 + 0.2 * pulse))
	draw_circle(Vector2(x, yh), 4.0, col)
