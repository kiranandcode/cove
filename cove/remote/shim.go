package main

// A shim fronts a session daemon older than protoVersion 3, one that lets a
// single client in at a time and can't upgrade itself, so its session can be
// viewed from the host and upgraded later without touching its program.
//
// The shim takes over the session's socket path (the old daemon's socket is
// hard-linked to sock.old first, so the path never goes missing) and becomes
// the old daemon's only client. Everything else is the ordinary daemon: the
// Mac and any viewers attach to the shim, which keeps its own ring with the
// old daemon's offsets, forwards input, resizes, cove-dir writes and kills
// upstream, and queues the agent's cove-dir lines until the Mac takes them.
// Taking over costs the attached Mac one reconnect, like a network blip.
//
// SIGTERM undoes it: the old socket goes back to its path and the shim exits;
// the Mac reconnects to the old daemon as if nothing happened.

import (
	"bufio"
	"encoding/base64"
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"sync"
	"syscall"
	"time"
)

type upstream struct {
	mu     sync.Mutex
	sock   string // the old daemon's socket (sock.old)
	client string // our client id there; the old daemon keeps one input stream
	daemon int    // the old daemon's pid
	conn   net.Conn
	fw     *frameWriter
	paused bool
	idle   chan struct{} // the loop is parked (paused)
	go_    chan struct{}

	inBuf  []byte // input the old daemon hasn't acked
	inBase int64
	inNext int64
}

type upstreamState struct {
	Sock   string `json:"sock"`
	Client string `json:"client"`
	Daemon int    `json:"daemon"`
	InBuf  []byte `json:"in_buf"`
	InBase int64  `json:"in_base"`
	InNext int64  `json:"in_next"`
}

func resumeUpstream(s *upstreamState) *upstream {
	return &upstream{sock: s.Sock, client: s.Client, daemon: s.Daemon, inBuf: s.InBuf, inBase: s.InBase,
		inNext: s.InNext, idle: make(chan struct{}, 1), go_: make(chan struct{}, 1)}
}

func (u *upstream) state() *upstreamState {
	u.mu.Lock()
	defer u.mu.Unlock()
	return &upstreamState{Sock: u.sock, Client: u.client, Daemon: u.daemon,
		InBuf: append([]byte(nil), u.inBuf...), InBase: u.inBase, InNext: u.inNext}
}

func (u *upstream) send(t byte, p []byte) {
	u.mu.Lock()
	fw := u.fw
	u.mu.Unlock()
	if fw != nil {
		fw.write(t, p)
	}
}

func (u *upstream) input(data []byte) {
	u.mu.Lock()
	off := u.inNext
	u.inBuf = append(u.inBuf, data...)
	u.inNext += int64(len(data))
	fw := u.fw
	u.mu.Unlock()
	if fw != nil {
		fw.offset(fInput, off, data)
	}
}

// pause stops reading from the old daemon (for our own upgrade): what we
// haven't read, it replays to the new binary, which resumes at our head.
func (u *upstream) pause() {
	u.mu.Lock()
	u.paused = true
	c := u.conn
	u.mu.Unlock()
	if c != nil {
		c.Close()
	}
	select {
	case <-u.idle:
	case <-time.After(time.Second):
	}
}

func (u *upstream) unpause() {
	u.mu.Lock()
	u.paused = false
	u.mu.Unlock()
	select {
	case u.go_ <- struct{}{}:
	default:
	}
}

func (u *upstream) loop(d *daemon) {
	first := true
	for {
		u.mu.Lock()
		paused := u.paused
		u.mu.Unlock()
		if paused {
			u.idle <- struct{}{}
			<-u.go_
			continue
		}
		err := u.connectOnce(d, first)
		first = false
		if d.isExited() {
			return
		}
		u.mu.Lock()
		paused = u.paused
		u.mu.Unlock()
		if !paused {
			log.Printf("upstream: %v", err)
			if !alive(u.daemon) {
				// The old daemon died without saying the program ended.
				d.mu.Lock()
				d.exited, d.exitCode = true, -1
				d.cond.Broadcast()
				d.mu.Unlock()
				log.Printf("upstream daemon %d is gone", u.daemon)
				return
			}
			time.Sleep(200 * time.Millisecond)
		}
	}
}

func (u *upstream) connectOnce(d *daemon, first bool) error {
	c, err := net.Dial("unix", u.sock)
	if err != nil {
		return err
	}
	defer c.Close()
	fw := &frameWriter{w: c}
	d.mu.Lock()
	h := hello{Session: d.h.Session, Client: u.client, Resume: d.head, Cols: d.cols, Rows: d.rows}
	d.mu.Unlock()
	if first && h.Resume == 0 {
		// Starting out: take all the history the old daemon still has.
		h.Resume, h.Replay = -1, ringCap
	}
	if err := fw.json(fHello, h); err != nil {
		return err
	}
	r := bufio.NewReaderSize(c, 256<<10)
	f, err := readFrame(r)
	if err != nil {
		return err
	}
	if f.t != fWelcome {
		return errors.New("expected welcome")
	}
	var w welcome
	if err := json.Unmarshal(f.p, &w); err != nil {
		return err
	}
	d.mu.Lock()
	if d.head == 0 && d.start == 0 && len(d.ring) == 0 {
		d.start, d.head = w.From, w.From
		d.upUntil = w.Head
		d.upWait = w.Head > w.From
		d.cond.Broadcast()
	} else if w.From > d.head {
		log.Printf("upstream: %d bytes were lost", w.From-d.head)
	}
	if d.pid == 0 {
		d.pid = w.Pid
	}
	d.mu.Unlock()
	log.Printf("upstream connected: %+v", w)
	u.mu.Lock()
	if w.InAck > u.inBase {
		drop := min(w.InAck-u.inBase, int64(len(u.inBuf)))
		u.inBuf = u.inBuf[drop:]
		u.inBase += drop
	}
	u.conn, u.fw = c, fw
	pending := append([]byte(nil), u.inBuf...)
	base := u.inBase
	u.mu.Unlock()
	defer func() {
		u.mu.Lock()
		if u.conn == c {
			u.conn, u.fw = nil, nil
		}
		u.mu.Unlock()
	}()
	if len(pending) > 0 {
		fw.offset(fInput, base, pending)
	}
	for {
		f, err := readFrame(r)
		if err != nil {
			return err
		}
		switch f.t {
		case fOutput:
			off, data := u64(f.p)
			d.mu.Lock()
			d.appendOutput(off, data)
			d.mu.Unlock()
			d.touchActivity()
		case fInputAck:
			ack, _ := u64(f.p)
			u.mu.Lock()
			if ack > u.inBase {
				drop := min(ack-u.inBase, int64(len(u.inBuf)))
				u.inBuf = u.inBuf[drop:]
				u.inBase += drop
			}
			u.mu.Unlock()
		case fMeta:
			d.setMeta(f.p)
		case fAppend:
			var m fileMsg
			if json.Unmarshal(f.p, &m) == nil && appendRe.MatchString(m.Path) {
				p := filepath.Join(d.outDir, m.Path)
				os.MkdirAll(filepath.Dir(p), 0o700)
				if fh, err := os.OpenFile(p, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600); err == nil {
					fh.Write(m.Data)
					fh.Close()
				}
			}
		case fExit:
			var e struct{ Code int }
			json.Unmarshal(f.p, &e)
			d.mu.Lock()
			d.exited, d.exitCode = true, e.Code
			d.cond.Broadcast()
			d.mu.Unlock()
			log.Printf("program exited %d (upstream)", e.Code)
			return nil
		}
	}
}

// keepSocket puts the socket back if the old daemon removed the session dir
// on its way out before the Mac saw the exit.
func (u *upstream) keepSocket(d *daemon) {
	sock := filepath.Join(d.dir, "sock")
	if _, err := os.Stat(sock); err == nil || !d.isExited() {
		return
	}
	os.MkdirAll(d.dir, 0o700)
	ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: sock, Net: "unix"})
	if err != nil {
		return
	}
	ln.SetUnlinkOnClose(false)
	d.mu.Lock()
	old := d.ln
	d.ln = ln
	d.mu.Unlock()
	old.Close()
	log.Printf("session dir was removed; listening again")
}

func (u *upstream) unshim(d *daemon) {
	sock := filepath.Join(d.dir, "sock")
	if err := os.Rename(u.sock, sock); err != nil {
		log.Printf("unshim: %v", err)
	}
	os.Remove(filepath.Join(d.dir, "shim.json"))
	log.Printf("unshimmed: the old daemon has its socket back")
}

func (d *daemon) writeShimInfo() {
	b, _ := json.Marshal(map[string]any{"daemon": os.Getpid(), "proto": protoVersion, "upstream": d.up.daemon})
	writeAtomic(filepath.Join(d.dir, "shim.json"), b)
}

// startShim launches a shim for an old daemon's session and waits until it
// holds the socket.
func startShim(sess string) error {
	if !sessionRe.MatchString(sess) {
		return fmt.Errorf("bad session name %q", sess)
	}
	pid, proto, shim := sessionDaemon(sess)
	if shim {
		return errors.New("already shimmed")
	}
	if proto >= 3 {
		return errors.New("its daemon is new enough; no shim needed")
	}
	if !alive(pid) {
		return errors.New("no live daemon")
	}
	self, err := os.Executable()
	if err != nil {
		return err
	}
	dir := sessionDir(sess)
	logf, err := os.OpenFile(filepath.Join(dir, "log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if err != nil {
		return err
	}
	defer logf.Close()
	cmd := exec.Command(self, "serve", "--shim", sess)
	cmd.Stdout, cmd.Stderr = logf, logf
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	if err := cmd.Start(); err != nil {
		return err
	}
	exited := make(chan error, 1)
	go func() { exited <- cmd.Wait() }()
	for t := 0; t < 100; t++ {
		if _, _, s := sessionDaemon(sess); s {
			cmd.Process.Release()
			return nil
		}
		select {
		case err := <-exited:
			return fmt.Errorf("shim exited: %v (see %s/log)", err, dir)
		case <-time.After(100 * time.Millisecond):
		}
	}
	return errors.New("shim did not come up (see " + dir + "/log)")
}

func runShimDaemon(sess string) error {
	dir := sessionDir(sess)
	var info struct {
		Session string `json:"session"`
		Cmd     string `json:"cmd"`
		Cwd     string `json:"cwd"`
		Pid     int    `json:"pid"`
		Daemon  int    `json:"daemon"`
		Created int64  `json:"created"`
	}
	b, err := os.ReadFile(filepath.Join(dir, "info.json"))
	if err != nil {
		return err
	}
	if err := json.Unmarshal(b, &info); err != nil {
		return err
	}
	// Keep the old daemon's hello from its command line: its env and size.
	h := hello{Session: sess, Cmd: info.Cmd, Cwd: info.Cwd}
	if args, err := procArgs(info.Daemon); err == nil && len(args) >= 3 && args[1] == "serve" {
		if raw, err := base64.StdEncoding.DecodeString(args[2]); err == nil {
			json.Unmarshal(raw, &h)
		}
	}
	d := newDaemon(h)
	d.upWait = true // until the first welcome says how much history there is
	d.pid, d.created = info.Pid, info.Created
	d.cols, d.rows = h.Cols, h.Rows
	d.outDir = filepath.Join(dir, "shim-out")
	os.MkdirAll(d.outDir, 0o700)
	d.up = &upstream{sock: filepath.Join(dir, "sock.old"), daemon: info.Daemon,
		client: fmt.Sprintf("shim-%d-%d", os.Getpid(), time.Now().UnixNano()),
		idle:   make(chan struct{}, 1), go_: make(chan struct{}, 1)}

	// Take the path over without it ever going missing: listen beside it,
	// hard-link the old socket aside, then rename ours over the path.
	sock := filepath.Join(dir, "sock")
	tmp := sock + ".shim"
	os.Remove(tmp)
	ln, err := net.ListenUnix("unix", &net.UnixAddr{Name: tmp, Net: "unix"})
	if err != nil {
		return err
	}
	ln.SetUnlinkOnClose(false)
	os.Remove(d.up.sock)
	if err := os.Link(sock, d.up.sock); err != nil {
		os.Remove(tmp)
		return fmt.Errorf("link the old socket aside: %w", err)
	}
	if err := os.Rename(tmp, sock); err != nil {
		os.Remove(tmp)
		os.Remove(d.up.sock)
		return err
	}
	d.ln = ln
	d.writeShimInfo()
	log.Printf("shim %d fronts daemon %d for session %s", os.Getpid(), info.Daemon, sess)
	return d.run()
}
