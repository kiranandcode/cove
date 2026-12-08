package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"errors"
	"io"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"testing"
	"time"

	"github.com/creack/pty"
)

// --- the mux on its own ------------------------------------------------------------

func muxPair(t *testing.T) (client, server *muxConn) {
	ar, bw := io.Pipe()
	br, aw := io.Pipe()
	client = newMuxConn(bufio.NewReader(ar), aw)
	server = newMuxConn(bufio.NewReader(br), bw)
	go client.run()
	go server.run()
	t.Cleanup(func() { ar.Close(); br.Close() })
	return
}

// A channel whose reader stalls holds up only itself: the window bounds what
// is buffered for it, and the other channels keep flowing.
func TestMuxStalledChannelDoesntBlockOthers(t *testing.T) {
	client, server := muxPair(t)
	opened := make(chan *muxChan, 2)
	server.onOpen = func(ch *muxChan, o muxOpen) { opened <- ch }
	stalled, _ := client.open(muxOpen{Kind: "a"})
	live, _ := client.open(muxOpen{Kind: "b"})
	sa, sb := <-opened, <-opened
	if sa.id != stalled.id {
		sa, sb = sb, sa
	}
	wrote := make(chan int, 1)
	go func() {
		n, _ := sa.Write(make([]byte, 3*muxWindow)) // nobody reads stalled
		wrote <- n
	}()
	time.Sleep(200 * time.Millisecond)
	for i := 0; i < 50; i++ {
		msg := []byte("ping " + strconv.Itoa(i))
		if _, err := sb.Write(msg); err != nil {
			t.Fatal(err)
		}
		buf := make([]byte, 64)
		n, err := live.Read(buf)
		if err != nil || !bytes.Equal(buf[:n], msg) {
			t.Fatalf("live channel: %q %v", buf[:n], err)
		}
	}
	select {
	case n := <-wrote:
		t.Fatalf("a stalled channel took %d bytes past its window", n)
	default:
	}
	stalled.mu.Lock()
	buffered := stalled.inLen
	stalled.mu.Unlock()
	if buffered > muxWindow {
		t.Fatalf("%d bytes buffered for a stalled channel", buffered)
	}
	// Reading it lets the writer finish, every byte in order.
	got, _ := io.ReadAll(io.LimitReader(stalled, 3*muxWindow))
	if len(got) != 3*muxWindow {
		t.Fatalf("read %d", len(got))
	}
	if n := <-wrote; n != 3*muxWindow {
		t.Fatalf("wrote %d", n)
	}
	sa.Close()
	if _, err := stalled.Read(make([]byte, 1)); err != io.EOF {
		t.Fatalf("after close: %v", err)
	}
}

func TestFullJitterBounds(t *testing.T) {
	for n := 0; n < 30; n++ {
		ceil := min(backoffCap, backoffBase<<min(n, 16))
		for i := 0; i < 100; i++ {
			if d := fullJitter(n); d < 0 || d >= ceil {
				t.Fatalf("fullJitter(%d) = %v, want [0, %v)", n, d, ceil)
			}
		}
	}
}

func TestHandshakeSlotsCapAtTwo(t *testing.T) {
	t.Setenv("HOME", t.TempDir())
	a, b := handshakeSlot("h", nil), handshakeSlot("H", nil)
	got := make(chan *os.File)
	go func() { got <- handshakeSlot("h", nil) }()
	select {
	case <-got:
		t.Fatal("a third handshake slot")
	case <-time.After(500 * time.Millisecond):
	}
	if f := handshakeSlot("other", nil); f == nil {
		t.Fatal("another host shares the slots")
	} else {
		f.Close()
	}
	a.Close()
	select {
	case f := <-got:
		f.Close()
	case <-time.After(2 * time.Second):
		t.Fatal("a freed slot wasn't taken")
	}
	b.Close()
}

// --- attach over a link, against a host played by this machine -----------------------

type linkEnv struct {
	t    *testing.T
	home string // the Mac's HOME
	rem  string // the host's HOME
}

// newLinkEnv: a short HOME (unix socket paths are short) whose ssh runs the
// remote command here, as the host, under the host's own HOME. Touch
// $HOME/down to make the "network" refuse new connections.
func newLinkEnv(t *testing.T) *linkEnv {
	home, err := os.MkdirTemp("/tmp", "crl")
	if err != nil {
		t.Fatal(err)
	}
	e := &linkEnv{t: t, home: home, rem: filepath.Join(home, "r")}
	os.MkdirAll(e.rem, 0o700)
	os.MkdirAll(filepath.Join(home, ".config", "cove-remote"), 0o700)
	ssh := `#!/bin/sh
[ -f "$HOME/down" ] && exit 255
echo $$ >> "$HOME/ssh.pids"
for last; do :; done
HOME="$HOME/r" exec /bin/sh -c "$last"
`
	os.WriteFile(filepath.Join(home, "ssh"), []byte(ssh), 0o700)
	t.Cleanup(func() {
		pids, _ := filepath.Glob(filepath.Join(home, ".cache", "cove-link", "*.pid"))
		infos, _ := filepath.Glob(filepath.Join(e.rem, ".cache", "cove-remote", "*", "info.json"))
		for _, p := range infos {
			var info struct{ Pid, Daemon int }
			b, _ := os.ReadFile(p)
			json.Unmarshal(b, &info)
			syscall.Kill(-info.Pid, syscall.SIGKILL)
			syscall.Kill(info.Daemon, syscall.SIGKILL)
		}
		for _, p := range pids {
			b, _ := os.ReadFile(p)
			if pid, _ := strconv.Atoi(strings.TrimSpace(string(b))); pid > 0 {
				syscall.Kill(pid, syscall.SIGKILL)
			}
		}
		for _, p := range e.sshPids() {
			syscall.Kill(p, syscall.SIGKILL)
		}
		if t.Failed() {
			logs, _ := filepath.Glob(filepath.Join(home, ".cache", "cove-link", "*.log"))
			for _, l := range logs {
				b, _ := os.ReadFile(l)
				t.Logf("%s:\n%s", l, b)
			}
		}
		os.RemoveAll(home)
	})
	return e
}

func (e *linkEnv) env() []string {
	return append(os.Environ(), "HOME="+e.home, "TMPDIR="+e.home, "PATH="+e.home+":"+os.Getenv("PATH"),
		"COVE_REMOTE_BIN="+testBin, "COVE_SESSION=", "COVE_REMOTE_RESUME=", "SHELL=/bin/sh",
		"COVE_REMOTE_NO_CAFFEINATE=1", "ENV=", "PS1=$ ", "TERM=dumb")
}

func (e *linkEnv) sshPids() []int {
	b, _ := os.ReadFile(filepath.Join(e.home, "ssh.pids"))
	var out []int
	for _, f := range strings.Fields(string(b)) {
		if p, err := strconv.Atoi(f); err == nil {
			out = append(out, p)
		}
	}
	return out
}

type attached struct {
	cmd *exec.Cmd
	in  io.WriteCloser
	mu  sync.Mutex
	out bytes.Buffer
}

func (a *attached) Write(p []byte) (int, error) {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.out.Write(p)
}

func (a *attached) text() string {
	a.mu.Lock()
	defer a.mu.Unlock()
	return a.out.String()
}

func (e *linkEnv) attach(session, command string) *attached {
	e.t.Helper()
	a := &attached{}
	a.cmd = exec.Command(testBin, "attach", "--session", session, "host", "--", command)
	a.cmd.Env = e.env()
	a.cmd.Stdout = a
	var err error
	if a.in, err = a.cmd.StdinPipe(); err != nil {
		e.t.Fatal(err)
	}
	if err := a.cmd.Start(); err != nil {
		e.t.Fatal(err)
	}
	e.t.Cleanup(func() {
		a.in.Close()
		a.cmd.Process.Kill()
		a.cmd.Wait()
	})
	return a
}

func (e *linkEnv) linkStatus() linkStatus {
	cmd := exec.Command(testBin, "link-ctl", "host", "status")
	cmd.Env = e.env()
	out, _ := cmd.Output()
	var st linkStatus
	json.Unmarshal(out, &st)
	return st
}

func TestLinkCarriesEverySessionOnOneSSH(t *testing.T) {
	e := newLinkEnv(t)
	var as []*attached
	for i := 0; i < 6; i++ {
		as = append(as, e.attach("s"+strconv.Itoa(i), "echo hello-"+strconv.Itoa(i)+"; cat"))
	}
	for i, a := range as {
		waitFor(t, "session "+strconv.Itoa(i), func() bool { return strings.Contains(a.text(), "hello-"+strconv.Itoa(i)) })
	}
	if n := len(e.sshPids()); n != 1 {
		t.Fatalf("%d ssh connections for 6 sessions", n)
	}
	io.WriteString(as[3].in, "typed-here\n")
	waitFor(t, "echo of typing", func() bool { return strings.Count(as[3].text(), "typed-here") >= 2 })
	if st := e.linkStatus(); st.State != "open" || st.Channels != 6 || st.Handshakes != 1 {
		t.Fatalf("link status %+v", st)
	}

	// ls and send go over the same link.
	ls := exec.Command(testBin, "ls", "host")
	ls.Env = e.env()
	out, err := ls.CombinedOutput()
	if err != nil || strings.Count(string(out), "running") != 6 {
		t.Fatalf("ls: %v\n%s", err, out)
	}
	send := exec.Command(testBin, "send", "host", "--pause", "10ms", "s1", "sent-over-link")
	send.Env = e.env()
	if out, err := send.CombinedOutput(); err != nil {
		t.Fatalf("send: %v %s", err, out)
	}
	waitFor(t, "sent text", func() bool { return strings.Count(as[1].text(), "sent-over-link") >= 2 })
	if n := len(e.sshPids()); n != 1 {
		t.Fatalf("%d ssh connections after ls and send", n)
	}
	// A command that fails on the host keeps its status.
	kill := exec.Command(testBin, "kill", "host", "no-such")
	kill.Env = e.env()
	if out, err := kill.CombinedOutput(); err == nil || !strings.Contains(string(out), "no session no-such") {
		t.Fatalf("kill of a missing session: %v %s", err, out)
	}
}

// The link drops (the network went away and came back): every session comes
// back over one new ssh, at the byte it had reached.
func TestLinkDropResumesEverySessionOverOneHandshake(t *testing.T) {
	e := newLinkEnv(t)
	var as []*attached
	for i := 0; i < 5; i++ {
		as = append(as, e.attach("s"+strconv.Itoa(i), "echo hello-"+strconv.Itoa(i)+"; cat"))
	}
	for i, a := range as {
		waitFor(t, "session "+strconv.Itoa(i), func() bool { return strings.Contains(a.text(), "hello-"+strconv.Itoa(i)) })
	}
	os.WriteFile(filepath.Join(e.home, "down"), nil, 0o600)
	for _, p := range e.sshPids() {
		syscall.Kill(p, syscall.SIGKILL)
	}
	waitFor(t, "the link to notice", func() bool { st := e.linkStatus(); return st.State == "down" })
	time.Sleep(2 * time.Second)
	if n := len(e.sshPids()); n != 1 {
		t.Fatalf("%d connections reached the host while it was down", n-1)
	}
	os.Remove(filepath.Join(e.home, "down"))
	waitFor(t, "the link back", func() bool { return e.linkStatus().State == "open" })
	for i, a := range as {
		io.WriteString(a.in, "after-"+strconv.Itoa(i)+"\n")
	}
	for i, a := range as {
		waitFor(t, "typing after the drop", func() bool { return strings.Count(a.text(), "after-"+strconv.Itoa(i)) >= 2 })
		if n := strings.Count(a.text(), "hello-"+strconv.Itoa(i)); n != 1 {
			t.Fatalf("session %d: its greeting %d times (replayed instead of resumed)\n%q", i, n, a.text())
		}
	}
	if n := len(e.sshPids()); n != 2 {
		t.Fatalf("%d ssh connections, want 2 (one before, one after)", n)
	}
}

// pause holds the link down for everyone until resume.
func TestLinkPauseAndResume(t *testing.T) {
	e := newLinkEnv(t)
	a := e.attach("s0", "echo hello; cat")
	waitFor(t, "session", func() bool { return strings.Contains(a.text(), "hello") })
	ctl := func(what string) {
		cmd := exec.Command(testBin, "link-ctl", "host", what)
		cmd.Env = e.env()
		if out, err := cmd.CombinedOutput(); err != nil {
			t.Fatalf("%s: %v %s", what, err, out)
		}
	}
	ctl("pause")
	waitFor(t, "paused", func() bool { return e.linkStatus().State == "paused" })
	io.WriteString(a.in, "while-paused\n")
	time.Sleep(time.Second)
	if strings.Contains(a.text(), "while-paused") && strings.Count(a.text(), "while-paused") >= 2 {
		t.Fatal("typing reached the host while paused")
	}
	ctl("resume")
	waitFor(t, "typing delivered after resume", func() bool { return strings.Count(a.text(), "while-paused") >= 2 })
	if n := len(e.sshPids()); n != 2 {
		t.Fatalf("%d ssh connections", n)
	}
}

// An attach typed at an interactive shell survives being stopped and
// continued (as pausing reconnects did): the shell never sees the stop, never
// takes the terminal back, and typing reaches the session afterwards.
func TestAttachSurvivesJobControl(t *testing.T) {
	sh, err := exec.LookPath("zsh")
	args := []string{"-f", "-i"}
	if err != nil {
		if sh, err = exec.LookPath("bash"); err != nil {
			t.Skip("no zsh or bash")
		}
		args = []string{"--norc", "--noprofile", "-i"}
	}
	e := newLinkEnv(t)
	cmd := exec.Command(sh, args...)
	cmd.Env = append(e.env(), "PS1=PROMPT> ", "PROMPT=PROMPT> ")
	tty, err := pty.StartWithSize(cmd, &pty.Winsize{Cols: 120, Rows: 40})
	if err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { cmd.Process.Kill(); tty.Close(); cmd.Wait() })
	var mu sync.Mutex
	var out bytes.Buffer
	go func() {
		buf := make([]byte, 4096)
		for {
			n, err := tty.Read(buf)
			mu.Lock()
			out.Write(buf[:n])
			mu.Unlock()
			if err != nil {
				return
			}
		}
	}()
	text := func() string { mu.Lock(); defer mu.Unlock(); return out.String() }
	waitFor(t, "the prompt", func() bool { return strings.Contains(text(), "PROMPT> ") })
	io.WriteString(tty, testBin+" attach --predict off --session jc host -- 'echo hello-jc; cat'\r")
	// once in the typed command line, once from the session
	waitFor(t, "the session", func() bool { return strings.Count(text(), "hello-jc") >= 2 })
	pg, err := exec.Command("pgrep", "-f", "attach --predict off --session jc").Output()
	worker, _ := strconv.Atoi(strings.Fields(string(pg) + " 0")[0])
	if err != nil || worker == 0 {
		t.Fatalf("no attach process: %v", err)
	}
	mark := len(text())
	syscall.Kill(worker, syscall.SIGSTOP)
	time.Sleep(1500 * time.Millisecond)
	syscall.Kill(worker, syscall.SIGCONT)
	time.Sleep(500 * time.Millisecond)
	if after := text()[mark:]; strings.Contains(after, "PROMPT> ") || strings.Contains(strings.ToLower(after), "suspended") ||
		strings.Contains(strings.ToLower(after), "stopped") {
		ps, _ := exec.Command("sh", "-c", "ps -ax -o pid,ppid,pgid,tpgid,stat,command | grep -E 'session jc|cove-remote hold|zsh -f' | grep -v grep").Output()
		t.Fatalf("the shell took the terminal back: %q\npgrep: %q\n%s", after, pg, ps)
	}
	io.WriteString(tty, "after-cont\r")
	waitFor(t, "typing after the stop", func() bool { return strings.Count(text()[mark:], "after-cont") >= 2 })
	// The termling closing (the shell hung up) detaches the client.
	cmd.Process.Signal(syscall.SIGHUP)
	waitFor(t, "the client to detach", func() bool { return syscall.Kill(worker, 0) != nil })
}

// A command to a host that can't be reached fails after one attempt, as one
// ssh did, rather than waiting on the link's retries.
func TestLinkCommandFailsFastWhenUnreachable(t *testing.T) {
	e := newLinkEnv(t)
	os.WriteFile(filepath.Join(e.home, "down"), nil, 0o600)
	began := time.Now()
	ls := exec.Command(testBin, "ls", "host")
	ls.Env = e.env()
	out, err := ls.CombinedOutput()
	var ee *exec.ExitError
	if !errors.As(err, &ee) || ee.ExitCode() != 255 {
		t.Fatalf("ls of an unreachable host: %v %s", err, out)
	}
	if d := time.Since(began); d > 8*time.Second {
		t.Fatalf("ls took %v to fail", d)
	}
}

// An explicit attach wakes a sleeping host (one with a wake command) once,
// and the session comes up over the link.
func TestLinkWakesASleepingHost(t *testing.T) {
	e := newLinkEnv(t)
	down := filepath.Join(e.home, "down")
	os.WriteFile(down, nil, 0o600)
	os.WriteFile(filepath.Join(e.home, ".config", "cove-remote", "hosts"),
		[]byte("host wake echo woke >> "+e.home+"/woke; rm -f "+down+"\n"), 0o600)
	a := e.attach("s0", "echo hello; cat")
	waitFor(t, "the session after a wake", func() bool { return strings.Contains(a.text(), "hello") })
	b, _ := os.ReadFile(filepath.Join(e.home, "woke"))
	if n := strings.Count(string(b), "woke"); n != 1 {
		t.Fatalf("woken %d times", n)
	}
	if !strings.Contains(a.text(), "waking host") {
		t.Fatalf("no waking note: %q", a.text())
	}
}

// A viewer (attach --view) watches a session another client owns, over the
// same link, and its typing reaches the session too.
func TestLinkViewer(t *testing.T) {
	e := newLinkEnv(t)
	a := e.attach("s0", "echo hello; cat")
	waitFor(t, "session", func() bool { return strings.Contains(a.text(), "hello") })
	v := &attached{}
	v.cmd = exec.Command(testBin, "attach", "--view", "--session", "s0", "host")
	v.cmd.Env = e.env()
	v.cmd.Stdout = v
	v.in, _ = v.cmd.StdinPipe()
	if err := v.cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { v.in.Close(); v.cmd.Process.Kill(); v.cmd.Wait() })
	waitFor(t, "the viewer's replay", func() bool { return strings.Contains(v.text(), "hello") })
	io.WriteString(v.in, "from-viewer\n")
	waitFor(t, "viewer typing on the owner's screen", func() bool { return strings.Count(a.text(), "from-viewer") >= 2 })
	if n := len(e.sshPids()); n != 1 {
		t.Fatalf("%d ssh connections", n)
	}
}

// A client reconnecting on its own (here a hot upgrade) never wakes a sleeping
// host; a keystroke does, and isn't itself sent.
func TestLinkKeystrokeWakesButReconnectDoesnt(t *testing.T) {
	e := newLinkEnv(t)
	down := filepath.Join(e.home, "down")
	os.WriteFile(down, nil, 0o600)
	os.WriteFile(filepath.Join(e.home, ".config", "cove-remote", "hosts"),
		[]byte("host wake echo woke >> "+e.home+"/woke; rm -f "+down+"\n"), 0o600)
	a := &attached{}
	a.cmd = exec.Command(testBin, "attach", "--session", "s0", "host", "--", "echo hello; cat")
	a.cmd.Env = append(e.env(), "COVE_REMOTE_RESUME=0")
	a.cmd.Stdout = a
	a.in, _ = a.cmd.StdinPipe()
	if err := a.cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() { a.in.Close(); a.cmd.Process.Kill(); a.cmd.Wait() })
	waitFor(t, "the link to call the host asleep", func() bool { return e.linkStatus().State == "asleep" })
	time.Sleep(1500 * time.Millisecond)
	if _, err := os.Stat(filepath.Join(e.home, "woke")); err == nil {
		t.Fatal("a reconnect woke the host")
	}
	io.WriteString(a.in, "x")
	waitFor(t, "a keystroke's wake", func() bool { return strings.Contains(a.text(), "hello") })
	if strings.Contains(a.text(), "x") {
		t.Fatalf("the waking keystroke was sent: %q", a.text())
	}
}
