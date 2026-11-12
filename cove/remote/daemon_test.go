package main

// End-to-end tests of the session daemon: a real `serve` process (the test
// binary built as cove-remote) with real clients on its socket. They run on
// the Mac and on Linux.

import (
	"bufio"
	"bytes"
	"encoding/base64"
	"encoding/json"
	"fmt"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"regexp"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"
)

var testBin string

func TestMain(m *testing.M) {
	dir, err := os.MkdirTemp("", "cove-remote-test")
	if err != nil {
		panic(err)
	}
	testBin = filepath.Join(dir, "cove-remote")
	if b := os.Getenv("COVE_REMOTE_TEST_BIN"); b != "" {
		testBin = b // a cross-built binary, for a host without Go
	} else if out, err := exec.Command("go", "build", "-o", testBin, ".").CombinedOutput(); err != nil {
		panic(string(out))
	}
	code := m.Run()
	os.RemoveAll(dir)
	os.Exit(code)
}

// startSession runs a daemon for cmd under a private HOME, and returns the
// session dir.
func startSession(t *testing.T, cmd string) (home, dir string, daemon *exec.Cmd) {
	return startSessionWith(t, cmd, "status.json")
}

// startSessionWith waits for readyFile (old daemons write no status.json).
func startSessionWith(t *testing.T, cmd, readyFile string) (home, dir string, daemon *exec.Cmd) {
	t.Helper()
	home = t.TempDir()
	// Unix socket paths are short: keep HOME near the root.
	if len(home) > 60 {
		h, err := os.MkdirTemp("/tmp", "crt")
		if err != nil {
			t.Fatal(err)
		}
		t.Cleanup(func() { os.RemoveAll(h) })
		home = h
	}
	h := hello{Session: "t1", Client: "starter", Resume: -1, Cols: 100, Rows: 30, Cmd: cmd, Cwd: home}
	b, _ := json.Marshal(h)
	dir = filepath.Join(home, ".cache", "cove-remote", "t1")
	os.MkdirAll(dir, 0o700)
	logf, _ := os.Create(filepath.Join(home, "daemon.log"))
	daemon = exec.Command(testBin, "serve", base64.StdEncoding.EncodeToString(b))
	daemon.Env = append(os.Environ(), "HOME="+home, "SHELL=/bin/sh", "COVE_REMOTE_NO_CAFFEINATE=1", "ENV=", "PS1=$ ")
	daemon.Stdout, daemon.Stderr = logf, logf
	if err := daemon.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		daemon.Process.Kill()
		daemon.Wait()
		if t.Failed() {
			b, _ := os.ReadFile(filepath.Join(home, "daemon.log"))
			t.Logf("daemon log:\n%s", b)
		}
	})
	for i := 0; i < 100; i++ {
		if _, err := os.Stat(filepath.Join(dir, readyFile)); err == nil {
			return home, dir, daemon
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatal("daemon did not start")
	return
}

// tclient is a test client that reconnects (at the byte it reached) whenever
// its connection drops, the way attach and view do.
type tclient struct {
	t       *testing.T
	sock    string
	h       hello
	mu      sync.Mutex
	out     bytes.Buffer
	outOff  int64
	from    int64 // offset of out[0]
	fw      *frameWriter
	conn    net.Conn
	inSent  int64
	inBuf   []byte
	inBase  int64
	conns   int
	appends []string
	exited  bool
	stop    bool
}

func newClient(t *testing.T, dir, id string, viewer bool, cols, rows int) *tclient {
	return newClientFor(t, dir, "t1", id, viewer, cols, rows)
}

func newClientFor(t *testing.T, dir, sess, id string, viewer bool, cols, rows int) *tclient {
	c := &tclient{t: t, sock: filepath.Join(dir, "sock"), outOff: -1, from: -1,
		h: hello{Session: sess, Client: id, Resume: -1, Cols: cols, Rows: rows, Viewer: viewer, Replay: 1 << 20}}
	ready := make(chan struct{})
	go c.loop(ready)
	select {
	case <-ready:
	case <-time.After(5 * time.Second):
		t.Fatal("client did not connect")
	}
	t.Cleanup(c.close)
	return c
}

func (c *tclient) close() {
	c.mu.Lock()
	c.stop = true
	if c.conn != nil {
		c.conn.Close()
	}
	c.mu.Unlock()
}

func (c *tclient) loop(ready chan struct{}) {
	for {
		c.mu.Lock()
		stop := c.stop || c.exited
		c.mu.Unlock()
		if stop {
			return
		}
		c.once(ready)
		time.Sleep(20 * time.Millisecond)
	}
}

func (c *tclient) once(ready chan struct{}) {
	conn, err := net.Dial("unix", c.sock)
	if err != nil {
		return
	}
	defer conn.Close()
	fw := &frameWriter{w: conn}
	c.mu.Lock()
	c.h.Resume = c.outOff
	h := c.h
	c.mu.Unlock()
	fw.json(fHello, h)
	r := bufio.NewReader(conn)
	f, err := readFrame(r)
	if err != nil || f.t != fWelcome {
		return
	}
	var w welcome
	json.Unmarshal(f.p, &w)
	c.mu.Lock()
	if c.outOff >= 0 && w.From != c.outOff {
		c.t.Errorf("%s: resumed at %d, wanted %d", c.h.Client, w.From, c.outOff)
	}
	if c.from < 0 {
		c.from = w.From
	}
	c.outOff = w.From
	if w.InAck > c.inBase {
		c.inBuf = c.inBuf[w.InAck-c.inBase:]
		c.inBase = w.InAck
	}
	c.fw, c.conn = fw, conn
	c.conns++
	if len(c.inBuf) > 0 {
		fw.offset(fInput, c.inBase, c.inBuf)
	}
	c.mu.Unlock()
	if ready != nil {
		select {
		case <-ready:
		default:
			close(ready)
		}
	}
	defer func() {
		c.mu.Lock()
		c.fw, c.conn = nil, nil
		c.mu.Unlock()
	}()
	for {
		f, err := readFrame(r)
		if err != nil {
			return
		}
		c.mu.Lock()
		switch f.t {
		case fOutput:
			off, data := u64(f.p)
			if off != c.outOff {
				c.t.Errorf("%s: output at %d, expected %d", c.h.Client, off, c.outOff)
			}
			c.out.Write(data)
			c.outOff = off + int64(len(data))
		case fInputAck:
			ack, _ := u64(f.p)
			if ack > c.inBase {
				c.inBuf = c.inBuf[ack-c.inBase:]
				c.inBase = ack
			}
		case fAppend:
			var m fileMsg
			json.Unmarshal(f.p, &m)
			c.appends = append(c.appends, m.Path+":"+string(m.Data))
		case fExit:
			c.exited = true
		}
		c.mu.Unlock()
	}
}

func (c *tclient) typ(s string) {
	c.mu.Lock()
	defer c.mu.Unlock()
	off := c.inBase + int64(len(c.inBuf))
	c.inBuf = append(c.inBuf, s...)
	if c.fw != nil {
		c.fw.offset(fInput, off, []byte(s))
	}
}

func (c *tclient) resize(cols, rows int) {
	c.mu.Lock()
	defer c.mu.Unlock()
	if c.fw != nil {
		c.fw.json(fResize, map[string]int{"cols": cols, "rows": rows})
	}
}

func (c *tclient) text() string {
	c.mu.Lock()
	defer c.mu.Unlock()
	return c.out.String()
}

func waitFor(t *testing.T, what string, f func() bool) {
	t.Helper()
	for i := 0; i < 200; i++ {
		if f() {
			return
		}
		time.Sleep(50 * time.Millisecond)
	}
	t.Fatalf("timed out waiting for %s", what)
}

func status(t *testing.T, dir string) (cols, rows, clients int) {
	var st struct {
		Cols, Rows int
		Clients    []json.RawMessage
	}
	b, _ := os.ReadFile(filepath.Join(dir, "status.json"))
	json.Unmarshal(b, &st)
	return st.Cols, st.Rows, len(st.Clients)
}

func TestTwoClientsSeeEveryByteAndBothType(t *testing.T) {
	_, dir, _ := startSession(t, "")
	mac := newClient(t, dir, "mac", false, 100, 30)
	view := newClient(t, dir, "view", true, 80, 24)
	mac.typ("echo from-$((40+2))-mac\r")
	view.typ("echo from-$((40+3))-view\r")
	for _, c := range []*tclient{mac, view} {
		waitFor(t, c.h.Client+" sees both", func() bool {
			s := c.text()
			return strings.Contains(s, "from-42-mac") && strings.Contains(s, "from-43-view")
		})
	}
	// The viewer joined after the Mac; from where it joined, the streams match.
	mac.mu.Lock()
	view.mu.Lock()
	mb, vb := mac.out.Bytes(), view.out.Bytes()
	skip := view.from - mac.from
	if skip < 0 || !bytes.HasPrefix(mb[skip:], vb[:min(len(vb), len(mb)-int(skip))]) {
		t.Errorf("streams differ:\nmac  %q\nview %q", mb, vb)
	}
	view.mu.Unlock()
	mac.mu.Unlock()

	// One leaving ends nothing.
	view.close()
	mac.typ("echo still-$((1+1))\r")
	waitFor(t, "mac after the viewer left", func() bool { return strings.Contains(mac.text(), "still-2") })
	mac.close()
	time.Sleep(200 * time.Millisecond)
	again := newClient(t, dir, "view2", true, 80, 24)
	again.typ("echo back-$((3+4))\r")
	waitFor(t, "a new viewer after both left", func() bool { return strings.Contains(again.text(), "back-7") })
}

func TestResizeFollowsTheLatestClient(t *testing.T) {
	_, dir, _ := startSession(t, "")
	mac := newClient(t, dir, "mac", false, 100, 30)
	waitFor(t, "mac's size", func() bool { c, r, _ := status(t, dir); return c == 100 && r == 30 })
	view := newClient(t, dir, "view", true, 80, 24)
	waitFor(t, "two clients", func() bool { _, _, n := status(t, dir); return n == 2 })
	if c, r, _ := status(t, dir); c != 100 || r != 30 {
		t.Fatalf("a viewer opening took the size: %dx%d", c, r)
	}
	view.resize(90, 20)
	waitFor(t, "viewer's resize", func() bool { c, r, _ := status(t, dir); return c == 90 && r == 20 })
	mac.typ("x")
	waitFor(t, "typing on the Mac takes it back", func() bool { c, r, _ := status(t, dir); return c == 100 && r == 30 })
	view.typ("y")
	waitFor(t, "typing in the viewer takes it", func() bool { c, r, _ := status(t, dir); return c == 90 && r == 20 })
}

var counterRe = regexp.MustCompile(`c=(\d+)\b`)

// checkCounter says whether text holds c=first.. c=last with none missing or
// repeated.
func checkCounter(text string) (first, last int, err error) {
	first, last = -1, -1
	for _, m := range counterRe.FindAllStringSubmatch(text, -1) {
		n, _ := strconv.Atoi(m[1])
		if last >= 0 && n != last+1 {
			return first, last, fmt.Errorf("c=%d after c=%d", n, last)
		}
		if first < 0 {
			first = n
		}
		last = n
	}
	return first, last, nil
}

const counterCmd = `i=0; while [ $i -lt 100000 ]; do echo c=$i; i=$((i+1)); sleep 0.005; done`

func TestUpgradeInPlaceLosesNothing(t *testing.T) {
	_, dir, daemon := startSession(t, counterCmd)
	mac := newClient(t, dir, "mac", false, 100, 30)
	view := newClient(t, dir, "view", true, 80, 24)
	waitFor(t, "counting", func() bool { _, l, _ := checkCounter(mac.text()); return l > 50 })
	var info struct{ Pid int }
	b, _ := os.ReadFile(filepath.Join(dir, "info.json"))
	json.Unmarshal(b, &info)
	for round := 0; round < 3; round++ {
		before := statusStamp2(dir)
		if err := daemon.Process.Signal(syscall.SIGUSR2); err != nil {
			t.Fatal(err)
		}
		waitFor(t, "the upgrade", func() bool { return statusStamp2(dir) != before })
		_, l0, _ := checkCounter(mac.text())
		waitFor(t, "counting after the upgrade", func() bool { _, l, _ := checkCounter(mac.text()); return l > l0+40 })
	}
	waitFor(t, "the viewer catching up", func() bool {
		_, lm, _ := checkCounter(mac.text())
		_, lv, _ := checkCounter(view.text())
		return lv >= lm-5
	})
	for _, c := range []*tclient{mac, view} {
		first, last, err := checkCounter(c.text())
		if err != nil {
			t.Errorf("%s: %v", c.h.Client, err)
		}
		c.mu.Lock()
		conns := c.conns
		c.mu.Unlock()
		t.Logf("%s: c=%d..%d over %d connections", c.h.Client, first, last, conns)
		if conns < 4 {
			t.Errorf("%s connected %d times; the upgrades should have made it reconnect", c.h.Client, conns)
		}
	}
	// The program is the same process all along.
	if err := syscall.Kill(info.Pid, 0); err != nil {
		t.Errorf("the session's program %d is gone: %v", info.Pid, err)
	}
	var info2 struct{ Pid, Daemon int }
	b, _ = os.ReadFile(filepath.Join(dir, "info.json"))
	json.Unmarshal(b, &info2)
	if info2.Pid != info.Pid || info2.Daemon != daemon.Process.Pid {
		t.Errorf("info.json changed: %+v", info2)
	}
	// Input still reaches the pty: the tty echoes it into both streams.
	mac.typ("%%=")
	waitFor(t, "typed input echoed", func() bool { return strings.Contains(view.text(), "%%=") })
}

func statusStamp2(dir string) string {
	st, err := os.Stat(filepath.Join(dir, "status.json"))
	if err != nil {
		return ""
	}
	var s struct{ Daemon int }
	b, _ := os.ReadFile(filepath.Join(dir, "status.json"))
	json.Unmarshal(b, &s)
	// A resumed daemon rewrites it first thing; mtime alone can tie.
	return fmt.Sprint(st.ModTime().UnixNano(), st.Size(), s.Daemon, len(b), countLog(filepath.Dir(filepath.Dir(filepath.Dir(dir)))))
}

func countLog(home string) int {
	b, _ := os.ReadFile(filepath.Join(home, "daemon.log"))
	return bytes.Count(b, []byte("resumed after upgrade"))
}

func TestExitReachesEveryone(t *testing.T) {
	_, dir, _ := startSession(t, "")
	mac := newClient(t, dir, "mac", false, 100, 30)
	view := newClient(t, dir, "view", true, 80, 24)
	mac.typ("exit\r")
	time.Sleep(100 * time.Millisecond)
	waitFor(t, "exit frames", func() bool {
		mac.mu.Lock()
		view.mu.Lock()
		defer mac.mu.Unlock()
		defer view.mu.Unlock()
		return mac.exited && view.exited
	})
}

func TestOSCFilterDropsTitles(t *testing.T) {
	in := "a\x1b]0;claude\x07b\x1b]2;x\x1b\\c\x1b]7;file://h/p\x07d\x1b[31me\x1b]1;"
	var o oscFilter
	got := string(o.filter([]byte(in))) + string(o.filter([]byte("icon\x07f")))
	want := "abc\x1b]7;file://h/p\x07d\x1b[31mef"
	if got != want {
		t.Errorf("got %q, want %q", got, want)
	}
	// Split at every byte.
	var o2 oscFilter
	var sb strings.Builder
	for i := 0; i < len(in); i++ {
		sb.Write(o2.filter([]byte{in[i]}))
	}
	sb.Write(o2.filter([]byte("icon\x07f")))
	if sb.String() != want {
		t.Errorf("bytewise: got %q", sb.String())
	}
}

func TestRingKeepsOffsets(t *testing.T) {
	d := newDaemonForTest()
	d.mu.Lock()
	defer d.mu.Unlock()
	d.appendOutput(0, []byte("hello"))
	d.appendOutput(3, []byte("lo world")) // overlaps: only " world" is new
	if string(d.ring) != "hello world" || d.head != 11 {
		t.Fatalf("ring %q head %d", d.ring, d.head)
	}
	d.appendOutput(20, []byte("x")) // a gap restarts the ring there
	if d.start != 20 || d.head != 21 || string(d.ring) != "x" {
		t.Fatalf("after a gap: start %d head %d ring %q", d.start, d.head, d.ring)
	}
}

func newDaemonForTest() *daemon {
	d := &daemon{inRecv: map[string]int64{}, clients: map[*dconn]bool{}}
	d.cond = sync.NewCond(&d.mu)
	return d
}

// TestShimFrontsAnOldDaemon needs an old (pre-view) binary in
// COVE_REMOTE_OLD_BIN: it starts a session with it, attaches a Mac-like
// client, fronts it with a shim, adds a viewer, upgrades the shim in place,
// then takes the shim away again, checking the counter never skips or repeats.
func TestShimFrontsAnOldDaemon(t *testing.T) {
	old := os.Getenv("COVE_REMOTE_OLD_BIN")
	if old == "" {
		t.Skip("COVE_REMOTE_OLD_BIN not set")
	}
	saved := testBin
	testBin = old
	home, dir, oldDaemon := startSessionOld(t, counterCmd)
	testBin = saved
	mac := newClient(t, dir, "mac", false, 100, 30)
	waitFor(t, "counting", func() bool { _, l, _ := checkCounter(mac.text()); return l > 30 })

	run := func(args ...string) string {
		cmd := exec.Command(testBin, args...)
		cmd.Env = append(os.Environ(), "HOME="+home)
		out, err := cmd.CombinedOutput()
		if err != nil {
			t.Fatalf("%v: %v\n%s", args, err, out)
		}
		return string(out)
	}
	t.Log(run("local-upgrade", "--shim", "t1"))
	pid, proto, shim := sessionDaemonIn(home, "t1")
	if !shim || proto != protoVersion {
		t.Fatalf("no shim: pid %d proto %d", pid, proto)
	}
	view := newClient(t, dir, "view", true, 80, 24)
	_, l0, _ := checkCounter(mac.text())
	waitFor(t, "counting through the shim", func() bool { _, l, _ := checkCounter(view.text()); return l > l0+30 })
	// The agent's hook lines still reach the Mac (and only the Mac).
	os.WriteFile(filepath.Join(dir, "cove", "notify.jsonl"), []byte(`{"event":"Stop"}`+"\n"), 0o600)
	waitFor(t, "a notify line through the shim", func() bool {
		mac.mu.Lock()
		defer mac.mu.Unlock()
		return len(mac.appends) > 0 && strings.Contains(mac.appends[0], `notify.jsonl:{"event":"Stop"}`)
	})
	view.mu.Lock()
	if len(view.appends) > 0 {
		t.Errorf("a viewer got cove-dir lines: %q", view.appends)
	}
	view.mu.Unlock()

	t.Log(run("local-upgrade"))
	_, l1, _ := checkCounter(mac.text())
	waitFor(t, "counting after the shim upgraded", func() bool { _, l, _ := checkCounter(view.text()); return l > l1+30 })

	syscall.Kill(pid, syscall.SIGTERM) // unshim
	view.close()
	_, l2, _ := checkCounter(mac.text())
	waitFor(t, "counting on the old daemon again", func() bool { _, l, _ := checkCounter(mac.text()); return l > l2+30 })
	if err := oldDaemon.Process.Signal(syscall.Signal(0)); err != nil {
		t.Errorf("the old daemon died: %v", err)
	}
	for _, c := range []*tclient{mac, view} {
		first, last, err := checkCounter(c.text())
		if err != nil {
			t.Errorf("%s: %v", c.h.Client, err)
		}
		t.Logf("%s: c=%d..%d over %d connections", c.h.Client, first, last, c.conns)
	}
}

func startSessionOld(t *testing.T, cmd string) (string, string, *exec.Cmd) {
	return startSessionWith(t, cmd, "info.json")
}

func sessionDaemonIn(home, sess string) (int, int, bool) {
	saved := os.Getenv("HOME")
	os.Setenv("HOME", home)
	defer os.Setenv("HOME", saved)
	return sessionDaemon(sess)
}
