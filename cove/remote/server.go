package main

// The remote half: `bridge` (run by ssh, one per connection) and `serve` (the
// session daemon, one per session, outlives every connection).
//
// The daemon owns the pty and keeps the last ringCap bytes of its output with
// absolute offsets. It is a plain byte pipe (no screen model, unlike tmux), so
// the local kitty renders the program exactly as if it ran locally and keeps
// its own native scrollback.

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"log"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"regexp"
	"sort"
	"strings"
	"sync"
	"sync/atomic"
	"syscall"
	"time"

	"github.com/creack/pty"
	"golang.org/x/sys/unix"
	"golang.org/x/term"
)

const ringCap = 8 << 20

var sessionRe = regexp.MustCompile(`^[A-Za-z0-9._-]{1,64}$`)

func baseDir() string {
	return filepath.Join(os.Getenv("HOME"), ".cache", "cove-remote")
}

func sessionDir(s string) string { return filepath.Join(baseDir(), s) }

// --- bridge ------------------------------------------------------------------

func runBridge() error {
	if term.IsTerminal(0) {
		// ssh -tt gives us a pty (so sshd sets TCP_NODELAY: no Nagle delay on
		// keystrokes); make it a clean 8-bit pipe before any frame crosses it.
		if _, err := term.MakeRaw(0); err != nil {
			return err
		}
	}
	os.Stdout.WriteString(readyMarker)
	return serveBridge(bufio.NewReaderSize(os.Stdin, 64<<10), os.Stdout)
}

// serveBridge carries one client's frames to its session daemon, starting it
// if need be: for a `bridge` over its own ssh, or a link's mux channel.
func serveBridge(in *bufio.Reader, out io.Writer) error {
	f, err := readFrame(in)
	if err != nil {
		return err
	}
	if f.t != fHello {
		return errors.New("expected hello")
	}
	var h hello
	if err := json.Unmarshal(f.p, &h); err != nil {
		return err
	}
	if !sessionRe.MatchString(h.Session) {
		return fmt.Errorf("bad session name %q", h.Session)
	}
	conn, err := dialOrStart(h)
	if err != nil {
		return err
	}
	fw := &frameWriter{w: conn}
	if err := fw.write(fHello, f.p); err != nil {
		return err
	}
	done := make(chan struct{}, 2)
	go func() { io.Copy(out, conn); done <- struct{}{} }()
	go func() { io.Copy(conn, in); done <- struct{}{} }()
	<-done
	conn.Close()
	return nil
}

func dialOrStart(h hello) (net.Conn, error) {
	sock := filepath.Join(sessionDir(h.Session), "sock")
	if c, err := net.Dial("unix", sock); err == nil {
		return c, nil
	}
	if err := os.MkdirAll(sessionDir(h.Session), 0o700); err != nil {
		return nil, err
	}
	self, err := os.Executable()
	if err != nil {
		return nil, err
	}
	b, _ := json.Marshal(h)
	logf, err := os.OpenFile(filepath.Join(sessionDir(h.Session), "log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return nil, err
	}
	defer logf.Close()
	cmd := exec.Command(self, "serve", base64.StdEncoding.EncodeToString(b))
	cmd.Stdout, cmd.Stderr = logf, logf
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return nil, err
	}
	go cmd.Wait()
	deadline := time.Now().Add(8 * time.Second)
	for time.Now().Before(deadline) {
		if c, err := net.Dial("unix", sock); err == nil {
			return c, nil
		}
		time.Sleep(30 * time.Millisecond)
	}
	return nil, errors.New("session daemon did not start (see " + sessionDir(h.Session) + "/log)")
}

// --- daemon ------------------------------------------------------------------
//
// One daemon per session. It serves any number of clients at once: the Mac's
// termling (through a bridge) and viewers on the host itself (`view`), each
// with its own output position, so every one sees every byte and any of them
// can type. The pty is as big as the client that most recently resized or
// typed (tmux's "latest"); a viewer that only watches never resizes it.
//
// The output comes from the program's pty, or, for a shim (shim.go), from an
// older single-client daemon that this one fronts.

type daemon struct {
	mu    sync.Mutex
	cond  *sync.Cond
	ring  []byte
	start int64 // offset of ring[0]
	head  int64 // offset of the next output byte

	inRecv map[string]int64     // input bytes received, per client process
	inSeen map[string]time.Time // when each client last attached (to prune inRecv)

	clients    map[*dconn]bool
	board      *dconn // the newest non-viewer client: cove-dir lines go to it
	attaches   int
	sizeOwner  string // client id whose size the pty has
	cols, rows int

	exited     bool
	exitCode   int
	delivered  bool // a client got the EXIT frame
	lastDetach time.Time

	h       hello // what started the session
	created int64
	dir     string
	coveDir string // the remote agent's KITTY_COVE_DIR
	outDir  string // where cove-dir lines wait for the Mac (coveDir, or a shim's own)
	meta    []byte
	label   []byte

	pid  int // the session's program (its process group leader)
	proc *os.Process
	ptmx *os.File
	up   *upstream // set for a shim
	// upWait holds clients off until a shim has the old daemon's history up
	// to where it stood when we connected, so a resuming client finds its byte.
	upWait  bool
	upUntil int64

	ln        *net.UnixListener
	upgrading bool
	parked    chan struct{} // the output reader stopped for an upgrade
	resume    chan struct{} // the upgrade failed: carry on

	activityAt atomic.Int64 // unix nanos of the last last-activity write
}

type dconn struct {
	c      net.Conn
	fw     *frameWriter
	alive  bool
	client string
	viewer bool
	cols   int
	rows   int
}

func newDaemon(h hello) *daemon {
	d := &daemon{h: h, dir: sessionDir(h.Session), inRecv: map[string]int64{}, inSeen: map[string]time.Time{},
		clients: map[*dconn]bool{}, lastDetach: time.Now(), parked: make(chan struct{}, 1), resume: make(chan struct{}, 1)}
	d.cond = sync.NewCond(&d.mu)
	d.coveDir = filepath.Join(d.dir, "cove")
	d.outDir = d.coveDir
	for _, sub := range []string{"events", "mail", "prompts", "shots"} {
		os.MkdirAll(filepath.Join(d.coveDir, sub), 0o700)
	}
	return d
}

func runServe(args []string) error {
	if len(args) == 2 && args[0] == "--handoff" {
		return resumeHandoff(args[1])
	}
	if len(args) == 2 && args[0] == "--shim" {
		return runShimDaemon(args[1])
	}
	raw, err := base64.StdEncoding.DecodeString(args[0])
	if err != nil {
		return err
	}
	var h hello
	if err := json.Unmarshal(raw, &h); err != nil {
		return err
	}
	d := newDaemon(h)
	sock := filepath.Join(d.dir, "sock")
	if c, err := net.Dial("unix", sock); err == nil {
		c.Close()
		return errors.New("session already running")
	}
	os.Remove(sock)
	ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: sock, Net: "unix"})
	if err != nil {
		return err
	}
	ln.SetUnlinkOnClose(false) // an upgrade hands the socket on; the end removes the dir
	d.ln = ln
	if err := d.startChild(h); err != nil {
		os.Remove(sock)
		return err
	}
	d.created = time.Now().Unix()
	log.Printf("session %s: pid %d, cmd %q, cwd %q", h.Session, d.pid, h.Cmd, h.Cwd)
	if h.Name != "" {
		d.setLabel(startLabel(h.Name))
	}
	d.writeInfo()
	d.touchActivity()
	if os.Getenv("COVE_REMOTE_NO_CAFFEINATE") == "" {
		keepAwake(os.Getpid())
	}
	return d.run()
}

func (d *daemon) writeInfo() {
	info, _ := json.Marshal(map[string]any{"session": d.h.Session, "cmd": d.h.Cmd, "cwd": d.h.Cwd,
		"pid": d.pid, "daemon": os.Getpid(), "created": d.created, "proto": protoVersion})
	writeAtomic(filepath.Join(d.dir, "info.json"), info)
}

func writeAtomic(p string, b []byte) {
	if os.WriteFile(p+".tmp", b, 0o600) == nil {
		os.Rename(p+".tmp", p)
	}
}

// run serves until the session is over: its program ended and a client saw
// that, or nobody has looked for an hour since.
func (d *daemon) run() error {
	if d.up != nil {
		go d.up.loop(d)
	} else {
		go d.readPty()
		go d.watchMeta()
	}
	go d.pumpCoveDir()
	go d.acceptLoop()
	go d.signals()
	d.writeStatus()
	for {
		time.Sleep(time.Second)
		if d.up != nil {
			d.up.keepSocket(d)
		}
		d.mu.Lock()
		done := d.exited && (d.delivered || (len(d.clients) == 0 && time.Since(d.lastDetach) > time.Hour))
		d.mu.Unlock()
		if done {
			time.Sleep(500 * time.Millisecond)
			d.ln.Close()
			os.RemoveAll(d.dir)
			return nil
		}
	}
}

func (d *daemon) acceptLoop() {
	for {
		d.mu.Lock()
		ln := d.ln
		d.mu.Unlock()
		c, err := ln.Accept()
		if err != nil {
			d.mu.Lock()
			swapped := d.ln != ln
			d.mu.Unlock()
			if swapped {
				continue
			}
			time.Sleep(100 * time.Millisecond)
			continue
		}
		go d.serveConn(c)
	}
}

func (d *daemon) signals() {
	sigs := make(chan os.Signal, 2)
	signal.Notify(sigs, syscall.SIGUSR2, syscall.SIGTERM, syscall.SIGINT)
	for s := range sigs {
		if s == syscall.SIGUSR2 {
			if err := d.upgrade(); err != nil {
				log.Printf("upgrade: %v", err)
			}
			continue
		}
		if d.up != nil {
			d.up.unshim(d)
			os.Exit(0)
		}
		// A plain daemon ends its session, as before.
		syscall.Kill(-d.pid, syscall.SIGHUP)
		os.RemoveAll(d.dir)
		os.Exit(0)
	}
}

func (d *daemon) startChild(h hello) error {
	shell := os.Getenv("SHELL")
	for _, sh := range []string{"/bin/zsh", "/bin/bash", "/bin/sh"} {
		if shell != "" {
			break
		}
		if _, err := os.Stat(sh); err == nil {
			shell = sh
		}
	}
	var argv []string
	if strings.TrimSpace(h.Cmd) == "" {
		argv = []string{shell, "-l"}
	} else {
		// Run the command in an interactive login shell (so PATH and rc files
		// apply), then stay in a shell: the termling doesn't vanish with its
		// output when the command ends.
		argv = []string{shell, "-l", "-i", "-c", h.Cmd + "\nexec " + shell + " -l"}
	}
	cmd := exec.Command(argv[0], argv[1:]...)
	cwd := h.Cwd
	if st, err := os.Stat(cwd); err != nil || !st.IsDir() {
		cwd = os.Getenv("HOME")
	}
	cmd.Dir = cwd
	cmd.Env = d.childEnv(h)
	rows, cols := h.Rows, h.Cols
	if rows <= 0 || cols <= 0 {
		rows, cols = 32, 110
	}
	ptmx, err := pty.StartWithSize(cmd, &pty.Winsize{Rows: uint16(rows), Cols: uint16(cols)})
	if err != nil {
		return err
	}
	d.ptmx, d.proc, d.pid = ptmx, cmd.Process, cmd.Process.Pid
	d.cols, d.rows, d.sizeOwner = cols, rows, h.Client
	return nil
}

func (d *daemon) childEnv(h hello) []string {
	env := map[string]string{}
	for _, kv := range os.Environ() {
		k, v, _ := strings.Cut(kv, "=")
		if strings.HasPrefix(k, "CLAUDE") || strings.HasPrefix(k, "SSH_") || k == "COVE_REMOTE_NO_CAFFEINATE" {
			continue
		}
		env[k] = v
	}
	for k, v := range h.Env {
		env[k] = v
	}
	// xterm-kitty needs kitty's terminfo, which the pro doesn't have installed;
	// the kitty checkout next to this binary does (macOS ncurses looks in 78/,
	// Linux in x/).
	if exe, err := os.Executable(); err == nil {
		ti := filepath.Join(filepath.Dir(exe), "..", "..", "terminfo")
		if hasKittyTerminfo(ti) {
			env["TERMINFO_DIRS"] = ti + ":" + terminfoSys
		} else if env["TERM"] == "xterm-kitty" && !hasKittyTerminfo(filepath.Join(os.Getenv("HOME"), ".terminfo"), "/usr/share/terminfo", "/lib/terminfo", "/usr/lib/terminfo") {
			env["TERM"] = "xterm-256color"
		}
	}
	if env["TERM"] == "" {
		env["TERM"] = "xterm-256color"
	}
	if env["COLORTERM"] == "" {
		env["COLORTERM"] = "truecolor"
	}
	// The Cove integration (hooks + cove MCP) reads and writes this directory;
	// the daemon mirrors it to and from the viewing Mac's /tmp/cove.
	env["KITTY_COVE_DIR"] = d.coveDir
	env["COVE_REMOTE"] = "1"
	out := make([]string, 0, len(env))
	for k, v := range env {
		out = append(out, k+"="+v)
	}
	return out
}

func hasKittyTerminfo(dirs ...string) bool {
	for _, dir := range dirs {
		for _, sub := range []string{"78", "x"} {
			if _, err := os.Stat(filepath.Join(dir, sub, "xterm-kitty")); err == nil {
				return true
			}
		}
	}
	return false
}

// appendOutput adds program output at offset off (the pty's next byte, or
// what an upstream daemon says). Called with d.mu held.
func (d *daemon) appendOutput(off int64, b []byte) {
	if end := off + int64(len(b)); end <= d.head {
		return
	} else if off < d.head {
		b = b[d.head-off:]
	} else if off > d.head { // a gap (only an upstream can have one)
		d.ring, d.start, d.head = nil, off, off
	}
	d.ring = append(d.ring, b...)
	d.head += int64(len(b))
	if d.upWait && d.head >= d.upUntil {
		d.upWait = false
	}
	if len(d.ring) > 2*ringCap {
		cut := len(d.ring) - ringCap
		d.ring = append([]byte(nil), d.ring[cut:]...)
		d.start += int64(cut)
	}
	d.cond.Broadcast()
}

func (d *daemon) readPty() {
	buf := make([]byte, 64<<10)
	waited := make(chan int, 1)
	go func() {
		st, err := d.proc.Wait()
		code := -1
		if err == nil {
			code = st.ExitCode()
		}
		waited <- code
	}()
	eof := make(chan struct{})
	go func() {
		for {
			n, err := d.ptmx.Read(buf)
			d.mu.Lock()
			if n > 0 {
				d.appendOutput(d.head, buf[:n])
			}
			upgrading := d.upgrading
			d.mu.Unlock()
			if n > 0 {
				d.touchActivity()
			}
			if upgrading {
				// Hold still while the upgrade snapshots the ring: anything
				// still unread stays in the pty for the new binary.
				d.parked <- struct{}{}
				<-d.resume
				d.ptmx.SetReadDeadline(time.Time{})
				continue
			}
			if err != nil {
				if errors.Is(err, os.ErrDeadlineExceeded) {
					continue
				}
				close(eof)
				return
			}
		}
	}()
	code := <-waited
	select {
	case <-eof:
	case <-time.After(300 * time.Millisecond): // a background job still holds the tty
	}
	d.mu.Lock()
	d.exited, d.exitCode = true, code
	d.cond.Broadcast()
	d.mu.Unlock()
	log.Printf("program exited %d", code)
}

// --- clients -------------------------------------------------------------------

func (d *daemon) serveConn(c net.Conn) {
	defer c.Close()
	r := bufio.NewReaderSize(c, 64<<10)
	f, err := readFrame(r)
	if err != nil || f.t != fHello {
		return
	}
	var h hello
	if err := json.Unmarshal(f.p, &h); err != nil {
		return
	}
	dc := &dconn{c: c, fw: &frameWriter{w: c}, alive: true, client: h.Client, viewer: h.Viewer, cols: h.Cols, rows: h.Rows}

	d.mu.Lock()
	for d.upWait && !d.exited {
		d.cond.Wait()
	}
	ownerHere := false
	for o := range d.clients {
		if o.client == d.sizeOwner {
			ownerHere = true
		}
	}
	d.clients[dc] = true
	if !dc.viewer {
		d.board = dc
	}
	first := d.attaches == 0
	d.attaches++
	d.inSeen[h.Client] = time.Now()
	d.pruneInputs()
	from := h.Resume
	fresh := from < 0 || from > d.head
	if fresh {
		back := h.Replay
		if back <= 0 {
			back = 1 << 20
		}
		from = max(d.start, d.head-back)
		// Start the replay on a line boundary rather than mid escape sequence.
		if from > d.start {
			if i := bytes.IndexByte(d.ring[from-d.start:], '\n'); i >= 0 {
				from += int64(i) + 1
			}
		}
	} else if from < d.start {
		from = d.start
	}
	// The Mac termling attaching afresh takes the size, as does whoever owned
	// it coming back, or anyone when its owner is gone. A viewer just opening
	// leaves it alone.
	claim := h.Cols > 0 && h.Rows > 0 && ((!h.Viewer && fresh) || h.Client == d.sizeOwner || !ownerHere)
	w := welcome{InAck: d.inRecv[h.Client], OutStart: d.start, Head: d.head, From: from,
		Created: first, Pid: d.pid, Exited: d.exited, Proto: protoVersion}
	metaNow, labelNow := d.meta, d.label
	d.mu.Unlock()
	log.Printf("client attached (%s, viewer %v, resume %d, from %d, head %d)", h.Client, h.Viewer, h.Resume, from, w.Head)
	if claim {
		d.setSize(h.Client, h.Cols, h.Rows)
	}
	d.mu.Lock()
	w.Cols, w.Rows = d.cols, d.rows
	d.mu.Unlock()
	d.writeStatus()

	if err := dc.fw.json(fWelcome, w); err != nil {
		d.detach(dc)
		return
	}
	if metaNow != nil {
		dc.fw.write(fMeta, metaNow)
	}
	if labelNow != nil && dc.viewer {
		dc.fw.write(fLabel, labelNow)
	}
	if fresh && !first {
		// A brand-new viewer: nudge full-screen programs into a redraw.
		go func() {
			time.Sleep(150 * time.Millisecond)
			d.mu.Lock()
			cols, rows := d.cols, d.rows
			d.mu.Unlock()
			d.resizeBackend(max(cols-1, 1), rows)
			time.Sleep(50 * time.Millisecond)
			d.resizeBackend(cols, rows)
		}()
	}
	go d.sendOutput(dc, from)

	for {
		f, err := readFrame(r)
		if err != nil {
			break
		}
		switch f.t {
		case fInput:
			off, data := u64(f.p)
			d.mu.Lock()
			recv := d.inRecv[dc.client]
			if off > recv { // a gap: the client resends from our ack on reconnect
				data = nil
			} else if skip := recv - off; skip > 0 {
				if skip >= int64(len(data)) {
					data = nil
				} else {
					data = data[skip:]
				}
			}
			d.inRecv[dc.client] = recv + int64(len(data))
			ack := d.inRecv[dc.client]
			takeSize := len(data) > 0 && dc.cols > 0 && d.sizeOwner != dc.client
			d.mu.Unlock()
			if takeSize { // typing here: the pty fits this terminal
				d.setSize(dc.client, dc.cols, dc.rows)
			}
			if len(data) > 0 {
				d.writeInput(data)
				d.touchActivity()
			}
			dc.fw.offset(fInputAck, ack, nil)
		case fResize:
			var sz struct{ Cols, Rows int }
			if json.Unmarshal(f.p, &sz) == nil && sz.Cols > 0 && sz.Rows > 0 {
				d.mu.Lock()
				dc.cols, dc.rows = sz.Cols, sz.Rows
				d.mu.Unlock()
				d.setSize(dc.client, sz.Cols, sz.Rows)
			}
		case fPing:
			dc.fw.write(fPong, f.p)
		case fPut:
			if d.up != nil {
				d.up.send(fPut, f.p)
			} else {
				var m fileMsg
				if json.Unmarshal(f.p, &m) == nil {
					d.putFile(m)
				}
			}
		case fLabel:
			if !dc.viewer {
				d.setLabel(f.p)
			}
		case fKill:
			if d.up != nil {
				d.up.send(fKill, nil)
			} else if d.pid > 0 {
				syscall.Kill(-d.pid, syscall.SIGHUP)
			}
		}
	}
	d.detach(dc)
	log.Printf("client detached (%s)", dc.client)
}

func (d *daemon) detach(dc *dconn) {
	d.mu.Lock()
	dc.alive = false
	delete(d.clients, dc)
	if d.board == dc {
		d.board = nil
		for o := range d.clients {
			if !o.viewer {
				d.board = o
			}
		}
	}
	if len(d.clients) == 0 {
		d.lastDetach = time.Now()
	}
	d.cond.Broadcast()
	d.mu.Unlock()
	d.writeStatus()
}

// pruneInputs forgets the input offsets of clients long gone. d.mu held.
func (d *daemon) pruneInputs() {
	if len(d.inSeen) <= 64 {
		return
	}
	live := map[string]bool{}
	for o := range d.clients {
		live[o.client] = true
	}
	for id, at := range d.inSeen {
		if !live[id] && time.Since(at) > 24*time.Hour {
			delete(d.inSeen, id)
			delete(d.inRecv, id)
		}
	}
}

func (d *daemon) writeInput(data []byte) {
	if d.up != nil {
		d.up.input(data)
	} else {
		d.ptmx.Write(data)
	}
}

// setSize gives the pty client's size, making it the size's owner.
func (d *daemon) setSize(client string, cols, rows int) {
	d.mu.Lock()
	d.sizeOwner = client
	same := d.cols == cols && d.rows == rows
	d.cols, d.rows = cols, rows
	d.mu.Unlock()
	if !same {
		d.resizeBackend(cols, rows)
		d.writeStatus()
	}
}

func (d *daemon) resizeBackend(cols, rows int) {
	if d.up != nil {
		b, _ := json.Marshal(map[string]int{"cols": cols, "rows": rows})
		d.up.send(fResize, b)
	} else if d.ptmx != nil {
		pty.Setsize(d.ptmx, &pty.Winsize{Rows: uint16(rows), Cols: uint16(cols)})
	}
}

func (d *daemon) setLabel(b []byte) {
	var l label
	if json.Unmarshal(b, &l) != nil {
		return
	}
	d.mu.Lock()
	if bytes.Equal(d.label, b) {
		d.mu.Unlock()
		return
	}
	d.label = append([]byte(nil), b...)
	var viewers []*dconn
	for o := range d.clients {
		if o.viewer {
			viewers = append(viewers, o)
		}
	}
	d.mu.Unlock()
	writeAtomic(filepath.Join(d.dir, "label.json"), b)
	for _, v := range viewers {
		v.fw.write(fLabel, b)
	}
}

func (d *daemon) setMeta(b []byte) {
	d.mu.Lock()
	d.meta = b
	var all []*dconn
	for o := range d.clients {
		all = append(all, o)
	}
	d.mu.Unlock()
	for _, o := range all {
		o.fw.write(fMeta, b)
	}
}

// writeStatus records who is attached and the pty's size, for `view`,
// `windows` and `ls`.
func (d *daemon) writeStatus() {
	d.mu.Lock()
	type cl struct {
		Client string `json:"client"`
		Viewer bool   `json:"viewer,omitempty"`
	}
	var cls []cl
	for o := range d.clients {
		cls = append(cls, cl{o.client, o.viewer})
	}
	st := map[string]any{"proto": protoVersion, "daemon": os.Getpid(), "cols": d.cols, "rows": d.rows,
		"clients": cls, "size_owner": d.sizeOwner, "shim": d.up != nil, "exited": d.exited}
	d.mu.Unlock()
	b, _ := json.Marshal(st)
	writeAtomic(filepath.Join(d.dir, "status.json"), b)
}

func (d *daemon) sendOutput(dc *dconn, pos int64) {
	for {
		d.mu.Lock()
		for dc.alive && pos >= d.head && !d.exited {
			d.cond.Wait()
		}
		if !dc.alive {
			d.mu.Unlock()
			return
		}
		if pos < d.start {
			pos = d.start
		}
		end := min(d.head, pos+(64<<10))
		chunk := append([]byte(nil), d.ring[pos-d.start:end-d.start]...)
		final := d.exited && end == d.head
		code := d.exitCode
		d.mu.Unlock()
		if len(chunk) > 0 {
			if dc.fw.offset(fOutput, pos, chunk) != nil {
				return
			}
			pos = end
		}
		if final {
			if dc.fw.json(fExit, map[string]int{"code": code}) == nil {
				d.mu.Lock()
				d.delivered = true
				d.mu.Unlock()
			}
			return
		}
	}
}

// --- activity, for the host's idle checker ------------------------------------

// activityEvery bounds how often last-activity is rewritten; idle checkers
// think in tens of minutes.
const activityEvery = 10 * time.Second

// touchActivity records real traffic in <session>/last-activity: a byte the
// program wrote or the user typed. Pings, acks, resizes and attaching don't
// count, so an open termling on an idle agent lets the host go to sleep
// (though a resize that makes the program redraw does). The file holds unix
// seconds, and its mtime says the same.
func (d *daemon) touchActivity() {
	now := time.Now().UnixNano()
	last := d.activityAt.Load()
	if now-last < int64(activityEvery) || !d.activityAt.CompareAndSwap(last, now) {
		return
	}
	p := filepath.Join(d.dir, "last-activity")
	if os.WriteFile(p+".tmp", []byte(fmt.Sprintf("%d\n", now/int64(time.Second))), 0o600) == nil {
		os.Rename(p+".tmp", p)
	}
}

// --- session metadata (what's running, where) ---------------------------------

func (d *daemon) watchMeta() {
	var last []byte
	cwdPid, cwd, cwdAt := -1, "", time.Time{}
	for {
		time.Sleep(time.Second)
		d.mu.Lock()
		exited := d.exited
		d.mu.Unlock()
		if exited {
			return
		}
		m := scanTree(d.pid)
		if m.Pid != cwdPid || time.Since(cwdAt) > 3*time.Second {
			cwdPid, cwd, cwdAt = m.Pid, cwdOf(m.Pid), time.Now()
		}
		m.Cwd = cwd
		if t, err := unix.IoctlGetTermios(int(d.ptmx.Fd()), ttyGetReq); err == nil {
			m.Echo = t.Lflag&unix.ECHO != 0 && t.Lflag&unix.ICANON != 0
		}
		b, _ := json.Marshal(m)
		if bytes.Equal(b, last) {
			continue
		}
		last = b
		d.setMeta(b)
	}
}

// --- cove dir mirror ------------------------------------------------------------
//
// The remote agent's hooks and cove MCP write notify.jsonl / commands.jsonl /
// events / mail into $KITTY_COVE_DIR here; each is taken whole (the same
// rename trick Cove.gd uses) and shipped to the viewer, which appends it to
// the real Cove's /tmp/cove. The viewer ships state.json, board.json and
// replies.jsonl back, so whoami/board/replies read the live Cove.

var putAllowed = map[string]bool{"state.json": true, "board.json": true, "replies.jsonl": true}

func (d *daemon) putFile(m fileMsg) {
	if !putAllowed[m.Path] {
		return
	}
	if m.Gz {
		zr, err := gzip.NewReader(bytes.NewReader(m.Data))
		if err != nil {
			return
		}
		data, err := io.ReadAll(zr)
		if err != nil {
			return
		}
		m.Data = data
	}
	p := filepath.Join(d.coveDir, m.Path)
	if m.Append {
		f, err := os.OpenFile(p, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
		if err == nil {
			f.Write(m.Data)
			f.Close()
		}
		return
	}
	tmp := p + ".tmp"
	if os.WriteFile(tmp, m.Data, 0o600) == nil {
		os.Rename(tmp, p)
	}
}

func (d *daemon) takeList() []string {
	names := []string{"notify.jsonl", "commands.jsonl"}
	seen := map[string]bool{}
	for _, sub := range []string{"events", "mail"} {
		ents, _ := os.ReadDir(filepath.Join(d.outDir, sub))
		for _, e := range ents {
			// a .taking left behind by a failed send is retried too
			if n := strings.TrimSuffix(e.Name(), ".taking"); strings.HasSuffix(n, ".jsonl") && !seen[sub+"/"+n] {
				seen[sub+"/"+n] = true
				names = append(names, sub+"/"+n)
			}
		}
	}
	sort.Strings(names)
	return names
}

func (d *daemon) pumpCoveDir() {
	for {
		time.Sleep(100 * time.Millisecond)
		d.mu.Lock()
		cur := d.board
		d.mu.Unlock()
		if cur == nil {
			continue // hold it until the Mac can deliver it (viewers can't)
		}
		for _, rel := range d.takeList() {
			p := filepath.Join(d.outDir, rel)
			taken := p + ".taking"
			if _, err := os.Stat(taken); err != nil {
				if os.Rename(p, taken) != nil {
					continue
				}
			}
			data, err := os.ReadFile(taken)
			if err != nil {
				continue
			}
			if len(data) == 0 || cur.fw.json(fAppend, fileMsg{Path: rel, Data: data, Append: true}) == nil {
				os.Remove(taken)
			}
		}
	}
}
