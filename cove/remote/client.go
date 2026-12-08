package main

// The local half: `attach` runs inside a termling in place of a shell. It owns
// the local tty, speaks frames to the remote daemon over `ssh -tt host
// cove-remote bridge`, and reconnects forever: output resumes from the exact
// byte it stopped at, unacknowledged input is resent, and in between typing is
// predicted locally so the link's latency isn't felt.

import (
	"bufio"
	"bytes"
	"compress/gzip"
	"encoding/binary"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"regexp"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/term"
)

var capReply = regexp.MustCompile(`\x1b\[\?7766;(\d)\$y`)

// termReports are what kitty sends on its own when a program has asked for
// them: focus in/out and mouse reports (SGR and X10). They aren't the user
// typing, so they don't wake a sleeping host.
var termReports = regexp.MustCompile(`(?s)\x1b\[(?:[IO]|<[0-9;]*[Mm]|M...)`)

type client struct {
	host      string
	remoteBin string
	h         hello
	logf      *os.File
	coveDir   string // local Cove dir to mirror, "" outside the Cove
	metaPath  string

	outMu  sync.Mutex // guards stdout, pred, outOff
	pred   predictor
	outOff int64

	inMu   sync.Mutex
	inBuf  []byte
	inBase int64 // offset of inBuf[0]
	inNext int64
	inSent int64 // how far this connection has sent

	connMu    sync.Mutex
	fw        *frameWriter
	connected bool
	everUp    bool
	downSince time.Time
	meta      meta
	rtt       time.Duration
	lastRecv  time.Time
	proto     int          // the daemon's protocol version (from welcome)
	upSince   time.Time    // welcome on this attempt (connectLoop only)
	route     string       // the ssh destination in use
	bridge    *localBridge // a direct ssh, for a host whose cove-remote predates the link
	linkConn  net.Conn     // our channel's socket to the host's link (link.go)
	linkState string       // what the link last said (connecting, down, open, ...)
	viewer    bool         // --view: watch (and type into) a session without owning it
	exiting   bool
	wake      chan struct{} // process a wake request during backoff
	waking    bool          // the host's wake command is running
	asleep    bool          // unreachable, and it has a wake command: typing wakes it
	wakeOK    bool          // an explicit attach or a keystroke asked for a wake

	maxBridges  int
	sessionLock *os.File
	backoff     bridgeBackoff
	retryAt     time.Time

	exitCode chan int
}

func shellQuote(s string) string {
	if s != "" && !strings.ContainsAny(s, " \t\n'\"\\$`!*?[]{}()<>|&;#~") {
		return s
	}
	return "'" + strings.ReplaceAll(s, "'", `'\''`) + "'"
}

func runAttach(args []string) error {
	leaveJobControl() // returns in the client (see fg.go)
	fs := flag.NewFlagSet("attach", flag.ExitOnError)
	session := fs.String("session", "", "remote session name (default: this termling's $COVE_SESSION)")
	cwd := fs.String("cwd", "", "remote working directory (default: the same path as here, else ~)")
	predictMode := fs.String("predict", "auto", "local echo prediction: auto (on slow links), on, off")
	replay := fs.Int64("replay", 1<<20, "bytes of history to replay into a fresh terminal")
	remoteBin := fs.String("remote-bin", os.Getenv("COVE_REMOTE_BIN"), "cove-remote path on the remote (default: same path as this binary)")
	view := fs.Bool("view", false, "watch the session as a viewer: no board mirror, and it keeps its size")
	fs.Usage = func() {
		fmt.Fprintln(os.Stderr, "usage: cove-remote attach [flags] HOST [-- command...]")
		fs.PrintDefaults()
	}
	var cmdArgs []string
	for i, a := range args {
		if a == "--" {
			cmdArgs = args[i+1:]
			args = args[:i]
			break
		}
	}
	fs.Parse(args)
	if fs.NArg() != 1 {
		fs.Usage()
		os.Exit(2)
	}
	c := &client{host: fs.Arg(0), outOff: -1, exitCode: make(chan int, 1), wake: make(chan struct{}, 1),
		viewer: *view, downSince: time.Now()}
	var err error
	if c.maxBridges, err = bridgeLimit(c.host); err != nil {
		return err
	}
	if c.remoteBin = *remoteBin; c.remoteBin == "" {
		c.remoteBin = remoteBinFor(c.host)
	}
	sess := *session
	if sess == "" {
		sess = os.Getenv("COVE_SESSION")
	}
	if sess == "" {
		host, _ := os.Hostname()
		sess = fmt.Sprintf("adhoc-%s-%d", strings.Split(host, ".")[0], os.Getpid())
	}
	if !sessionRe.MatchString(sess) {
		return fmt.Errorf("bad session name %q", sess)
	}
	dir := *cwd
	if dir == "" {
		dir, _ = os.Getwd()
	}
	var cmd string
	if len(cmdArgs) == 1 {
		cmd = cmdArgs[0] // one word may be a whole shell line: -- 'cd x && make'
	} else {
		q := make([]string, len(cmdArgs))
		for i, a := range cmdArgs {
			q[i] = shellQuote(a)
		}
		cmd = strings.Join(q, " ")
	}
	env := map[string]string{"COVE_REMOTE_FROM": shortHost()}
	for _, k := range []string{"TERM", "LANG", "LC_ALL", "LC_CTYPE", "COLORTERM", "COVE",
		"COVE_SESSION", "COVE_PARENT", "KITTY_WINDOW_ID"} {
		if v := os.Getenv(k); v != "" {
			env[k] = v
		}
	}
	// A hot upgrade (SIGUSR2) re-execs us with the byte we'd reached, so the
	// new binary resumes the stream instead of replaying history.
	// An explicit attach may wake a sleeping host; a hot upgrade isn't one.
	c.wakeOK = true
	if v := os.Getenv("COVE_REMOTE_RESUME"); v != "" {
		fmt.Sscan(v, &c.outOff)
		os.Unsetenv("COVE_REMOTE_RESUME")
		c.wakeOK = false
	}
	c.h = hello{Session: sess, Client: fmt.Sprintf("%s-%d-%d", shortHost(), os.Getpid(), time.Now().UnixNano()), Resume: -1, Cwd: dir, Cmd: cmd, Env: env, Replay: *replay, Viewer: *view}

	if os.Getenv("COVE_SESSION") != "" && !*view {
		c.coveDir = os.Getenv("KITTY_COVE_DIR")
		if c.coveDir == "" {
			c.coveDir = "/tmp/cove"
		}
		os.MkdirAll(filepath.Join(c.coveDir, "remote"), 0o755)
		c.metaPath = filepath.Join(c.coveDir, "remote", os.Getenv("COVE_SESSION")+".json")
	}
	logDir := filepath.Join(os.TempDir(), "cove-remote")
	os.MkdirAll(logDir, 0o700)
	c.logf, _ = os.OpenFile(filepath.Join(logDir, sess+".log"), os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)

	var oldTTY *term.State
	if term.IsTerminal(0) {
		var err error
		if oldTTY, err = term.MakeRaw(0); err != nil {
			return err
		}
	}
	stdinTTY := oldTTY != nil
	c.updateSize()
	c.pred.always = *predictMode == "on"
	// Ask kitty whether it has the prediction overlay (private mode 7766).
	// Asked again on every resize: a kitty warm reload reattaches us (with a
	// resize) to a kitty that may have gained it.
	probe := func() {
		if *predictMode != "off" && stdinTTY && strings.HasPrefix(os.Getenv("TERM"), "xterm-kitty") {
			os.Stdout.WriteString("\x1b[?7766$p")
		}
	}
	probe()

	// Job control can't stop or detach us (fg.go): a read or a tty change
	// from the background fails instead of stopping the process.
	signal.Ignore(syscall.SIGTSTP, syscall.SIGTTIN, syscall.SIGTTOU)
	sigs := make(chan os.Signal, 4)
	signal.Notify(sigs, syscall.SIGWINCH, syscall.SIGHUP, syscall.SIGTERM, syscall.SIGUSR2)
	go func() {
		for s := range sigs {
			if s == syscall.SIGWINCH {
				c.updateSize()
				c.outMu.Lock()
				os.Stdout.Write(c.pred.clear())
				c.pred.pend = c.pred.pend[:0]
				probe()
				c.outMu.Unlock()
				c.send(func(fw *frameWriter) { fw.json(fResize, map[string]int{"cols": c.h.Cols, "rows": c.h.Rows}) })
				continue
			}
			if s == syscall.SIGUSR2 {
				c.upgrade(oldTTY)
				continue
			}
			// The termling closed: detach. The remote session keeps running,
			// and its window on the host closes.
			time.AfterFunc(time.Second, func() { c.finish(0) }) // bound a blocked label write
			c.sendLabel(true)
			c.outMu.Lock()
			os.Stdout.Write(c.pred.clear())
			c.outMu.Unlock()
			c.finish(0)
		}
	}()
	go c.readStdin()
	go c.ticker()
	go c.mirrorLoop()
	go c.connectLoop()
	code := <-c.exitCode
	c.connMu.Lock()
	c.exiting = true
	c.bridge.stop()
	if c.linkConn != nil {
		c.linkConn.Close()
	}
	c.connMu.Unlock()
	c.outMu.Lock()
	os.Stdout.Write(c.pred.clear())
	c.outMu.Unlock()
	c.removeMeta()
	if oldTTY != nil {
		term.Restore(0, oldTTY)
	}
	os.Exit(code)
	return nil
}

// upgrade re-execs the (possibly rebuilt) binary in place, keeping the
// session and output position. The remote side is untouched.
func (c *client) upgrade(oldTTY *term.State) {
	exe, err := os.Executable()
	if err != nil {
		return
	}
	c.outMu.Lock() // no more output writes; exec keeps the lock moot
	os.Stdout.Write(c.pred.clear())
	env := append(os.Environ(), fmt.Sprintf("COVE_REMOTE_RESUME=%d", c.outOff))
	c.connMu.Lock()
	c.bridge.stop()
	if c.linkConn != nil {
		c.linkConn.Close()
	}
	defer c.connMu.Unlock() // serialize exec with bridge startup
	if oldTTY != nil {
		term.Restore(0, oldTTY)
	}
	c.logln("upgrading in place at output offset %d", c.outOff)
	err = syscall.Exec(exe, os.Args, env)
	c.logln("upgrade failed: %v", err) // still running the old code
	if oldTTY != nil {
		term.MakeRaw(0)
	}
	c.outMu.Unlock()
}

func (c *client) finish(code int) {
	select {
	case c.exitCode <- code:
	default:
	}
}

func shortHost() string {
	h, _ := os.Hostname()
	return strings.Split(h, ".")[0]
}

func (c *client) logln(format string, a ...any) {
	if c.logf != nil {
		fmt.Fprintf(c.logf, time.Now().Format("15:04:05.000 ")+format+"\n", a...)
	}
}

func (c *client) updateSize() {
	if w, h, err := term.GetSize(1); err == nil {
		c.h.Cols, c.h.Rows = w, h
	}
}

func (c *client) send(f func(fw *frameWriter)) {
	c.connMu.Lock()
	fw := c.fw
	c.connMu.Unlock()
	if fw != nil {
		f(fw)
	}
}

func (c *client) readStdin() {
	buf := make([]byte, 32<<10)
	for {
		n, err := os.Stdin.Read(buf)
		if n > 0 {
			data := append([]byte(nil), buf[:n]...)
			if m := capReply.FindSubmatchIndex(data); m != nil {
				v := data[m[2]]
				c.outMu.Lock()
				c.pred.enabled = v == '1' || v == '3'
				c.outMu.Unlock()
				c.logln("kitty prediction overlay: %v", v == '1' || v == '3')
				data = append(data[:m[0]], data[m[1]:]...)
			}
			if len(data) > 0 {
				c.input(data)
			}
		}
		if err != nil {
			c.finish(0)
			return
		}
	}
}

func (c *client) input(data []byte) {
	// Typing into a termling whose host is asleep wakes it. The keystroke
	// only asks for the wake: it isn't sent (an Enter shouldn't land in an
	// agent's prompt a minute later), nor is anything typed while it wakes.
	typed := len(termReports.ReplaceAll(data, nil)) > 0
	c.connMu.Lock()
	asleep, waking := c.asleep, c.waking
	if asleep && !waking && typed {
		c.wakeOK = true
	}
	c.connMu.Unlock()
	if asleep || waking {
		if asleep && !waking && typed {
			c.logln("typed while %s is asleep: waking it", c.host)
			c.dropLink()
			select {
			case c.wake <- struct{}{}:
			default:
			}
		}
		return
	}
	c.outMu.Lock()
	c.pred.onInput(data)
	os.Stdout.Write(c.pred.refresh(false))
	c.outMu.Unlock()

	c.inMu.Lock()
	c.inBuf = append(c.inBuf, data...)
	c.inNext += int64(len(data))
	c.inMu.Unlock()
	c.connMu.Lock()
	fw := c.fw
	c.connMu.Unlock()
	if fw != nil {
		c.flushInput(fw)
	}
}

// flushInput sends the input this connection hasn't sent yet, in order.
func (c *client) flushInput(fw *frameWriter) {
	c.inMu.Lock()
	defer c.inMu.Unlock()
	if c.inSent < c.inBase {
		c.inSent = c.inBase
	}
	if c.inSent >= c.inNext {
		return
	}
	if fw.offset(fInput, c.inSent, c.inBuf[c.inSent-c.inBase:]) == nil {
		c.inSent = c.inNext
	}
}

// dropLink ends this session's connection: its channel on the host's link
// (the link itself stays up), or a direct ssh, handshake and all.
func (c *client) dropLink() {
	c.connMu.Lock()
	defer c.connMu.Unlock()
	c.bridge.stop()
	if c.linkConn != nil {
		c.linkConn.Close()
	}
}

func (c *client) ticker() {
	t := time.NewTicker(100 * time.Millisecond)
	n := 0
	detached := false
	last := time.Now().Round(0) // wall clock: it jumps across a sleep, the monotonic one doesn't
	for range t.C {
		n++
		if now := time.Now().Round(0); now.Sub(last) > 2*time.Second {
			// The Mac just woke up. The old TCP connection is almost certainly
			// dead, so don't wait for timeouts to prove it. (A link probes its
			// own connection: our channel on it needn't go.)
			c.connMu.Lock()
			direct := c.bridge != nil
			c.connMu.Unlock()
			if direct {
				c.logln("woke after %v, reconnecting", now.Sub(last).Round(time.Second))
				c.dropLink()
			}
		}
		last = time.Now().Round(0)
		if n%10 == 0 && !detached && holderGone() {
			detached = true
			c.logln("the holder is gone (the shell has the terminal back): detaching")
			go func() {
				time.AfterFunc(time.Second, func() { c.finish(0) })
				c.sendLabel(true)
				c.finish(0)
			}()
		}
		c.outMu.Lock()
		c.pred.expire()
		c.connMu.Lock()
		down := !c.connected && (c.everUp || c.linkState != "") && time.Since(c.downSince) > 1500*time.Millisecond
		waking, asleep, paused := c.waking, c.asleep, c.linkState == "paused"
		c.connMu.Unlock()
		if paused && down {
			c.pred.status = "⏸ " + c.host + " link paused"
		} else if waking {
			c.pred.status = "⟳ waking " + c.host
		} else if asleep {
			c.pred.status = "⏾ " + c.host + " asleep, type to wake"
		} else if down {
			c.pred.status = "⟳ " + c.host
		} else {
			c.pred.status = ""
		}
		os.Stdout.Write(c.pred.refresh(false))
		c.outMu.Unlock()
		if n%20 == 0 {
			now := make([]byte, 8)
			binary.BigEndian.PutUint64(now, uint64(time.Now().UnixNano()))
			c.send(func(fw *frameWriter) { fw.write(fPing, now) })
		}
	}
}

func (c *client) connectLoop() {
	if c.viewer {
		c.sessionLock, _ = os.Open(os.DevNull) // viewers don't own the session
	} else if err := c.lockSession(); err != nil {
		c.logln("locking session: %v", err)
		fmt.Fprintln(os.Stderr, "cove-remote:", err)
		c.finish(1)
		return
	}
	for {
		err := c.connectOnce()
		c.connMu.Lock()
		if c.connected {
			c.downSince = time.Now()
		}
		c.connected, c.fw = false, nil
		c.connMu.Unlock()
		c.writeMeta()
		c.logln("disconnected: %v", err)
		select {
		case <-time.After(max(100*time.Millisecond, time.Until(c.retryAt))):
		case <-c.wake: // wakeHost may start now; SSH still observes retryAt
		}
	}
}

// routes lists the ssh destinations to try for host, best first. It reads
// ~/.config/cove-remote/routes on every connect, lines like
//
//	kirans-macbook-pro  Kirans-MacBook-Pro.local  kirans-macbook-pro
//
// so a same-LAN route can go ahead of Tailscale (which may be relayed through
// a far-off DERP server) and live clients pick up edits on their next reconnect.
func routes(host string) []string {
	b, err := os.ReadFile(filepath.Join(os.Getenv("HOME"), ".config", "cove-remote", "routes"))
	if err == nil {
		for _, line := range strings.Split(string(b), "\n") {
			f := strings.Fields(line)
			if len(f) >= 2 && !strings.HasPrefix(f[0], "#") && strings.EqualFold(f[0], host) {
				return f[1:]
			}
		}
	}
	return []string{host}
}

// connectOnce connects through the host's link, or, if the host's
// cove-remote is too old to serve one, over a direct ssh as before.
func (c *client) connectOnce() error {
	err := c.connectLink()
	if !errors.Is(err, errLegacy) {
		return err
	}
	c.logln("%s's cove-remote has no link support: dialing it directly", c.host)
	return c.connectOnceSSH()
}

// connectLink asks the host's link for a channel, waits on it (shown as
// reconnecting, or asleep / waking) until the link is up, then runs the
// session over the channel. The link does the dialing and the backoff, so
// coming back here soon is cheap: it's a local socket.
func (c *client) connectLink() error {
	c.retryAt = time.Now().Add(200*time.Millisecond + rand.N(300*time.Millisecond))
	c.upSince = time.Time{}
	c.connMu.Lock()
	if c.exiting {
		c.connMu.Unlock()
		return errors.New("detaching")
	}
	wake := c.wakeOK
	c.connMu.Unlock()
	conn, r, err := linkRequest(c.host, c.remoteBin, linkReq{Kind: "bridge", Wake: wake})
	if err != nil {
		c.retryAt = time.Now().Add(time.Second + rand.N(2*time.Second))
		return err
	}
	c.connMu.Lock()
	if c.exiting {
		c.connMu.Unlock()
		conn.Close()
		return errors.New("detaching")
	}
	c.linkConn = conn
	c.connMu.Unlock()
	defer func() {
		conn.Close()
		c.connMu.Lock()
		c.linkConn = nil
		c.connMu.Unlock()
	}()
	var st linkStatus
	for {
		if st, err = readStatus(r); err != nil {
			return fmt.Errorf("link: %w", err)
		}
		c.connMu.Lock()
		c.linkState = st.State
		first := false
		switch st.State {
		case "asleep":
			c.asleep, c.waking = true, false
		case "waking":
			first = !c.everUp && !c.waking
			c.asleep, c.waking, c.wakeOK = false, true, false // the request is spent
		case "down", "paused", "open":
			c.asleep, c.waking = false, false
		}
		c.connMu.Unlock()
		c.writeMeta()
		if first {
			c.outMu.Lock()
			fmt.Fprintf(os.Stdout, "\x1b[2m[cove-remote: waking %s]\x1b[0m\r\n", c.host)
			c.outMu.Unlock()
		}
		if st.State == "legacy" {
			return errLegacy
		}
		if st.State == "open" {
			break
		}
		if st.State != "connecting" {
			c.logln("link: %s %s", st.State, st.Detail)
		}
	}
	stop := c.watchdog(func() { conn.Close() })
	defer stop()
	return c.runSession(r, conn, st.Route)
}

func (c *client) connectOnceSSH() error {
	c.connMu.Lock()
	woke := c.asleep && c.wakeOK // a keystroke asked: no point trying first
	c.connMu.Unlock()
	if woke && !c.wakeHost() {
		return errors.New("wake failed")
	}
	err := c.tryRoutes()
	if !woke && c.unreachable(err) {
		// The host is down and knows how to be woken. Only an explicit attach
		// or a keystroke may wake it: an open termling reconnecting on its own
		// must never keep a hibernating box awake.
		c.connMu.Lock()
		ok := c.wakeOK
		c.connMu.Unlock()
		if ok {
			if !c.wakeHost() {
				return err
			}
			err = c.tryRoutes()
		}
	}
	sleeping := c.unreachable(err)
	c.connMu.Lock()
	was := c.asleep
	c.waking = false // connectVia cleared it if the woken host answered
	if sleeping {
		c.asleep = true
	}
	c.connMu.Unlock()
	if sleeping && !was {
		c.logln("%s is asleep; waiting for a keystroke to wake it", c.host)
	}
	return err // connectLoop writes the meta
}

// unreachable says whether err is ssh never reaching a host that has a wake
// command, rather than a link that was up and dropped.
func (c *client) unreachable(err error) bool {
	var ue unreachableError
	return err != nil && c.upSince.IsZero() && errors.As(err, &ue) && wakeCommand(c.host) != ""
}

// wakeHost runs the host's wake command (from ~/.config/cove-remote/hosts)
// once, spending the request for it, and says whether it's worth connecting.
// On success the client stays "waking" until the connection after it is up
// or has failed: a keystroke in between must neither be sent nor count as
// another request to wake.
func (c *client) wakeHost() bool {
	c.connMu.Lock()
	c.waking, c.wakeOK = true, false
	first := !c.everUp
	c.connMu.Unlock()
	c.writeMeta()
	if first {
		c.outMu.Lock()
		fmt.Fprintf(os.Stdout, "\x1b[2m[cove-remote: waking %s]\x1b[0m\r\n", c.host)
		c.outMu.Unlock()
	}
	c.logln("running %s's wake command", c.host)
	began := time.Now()
	err := runWake(c.host, c.logf)
	c.logln("wake finished after %v: %v", time.Since(began).Round(time.Second), err)
	c.connMu.Lock()
	if err != nil {
		c.waking, c.asleep = false, true
	} else {
		c.asleep = false
	}
	c.connMu.Unlock()
	c.writeMeta()
	return err == nil
}

func (c *client) tryRoutes() error {
	var err error
	rs := routes(c.host)
	for i, dest := range rs {
		// Every route but the last gets a short leash: a LAN name that doesn't
		// resolve or answer (we're elsewhere) should fail over fast.
		timeout := 20
		if i < len(rs)-1 {
			timeout = 4
		}
		if err = c.connectVia(dest, timeout); err == nil || !c.upSince.IsZero() {
			return err
		}
		c.logln("route %s failed: %v", dest, err)
		c.connMu.Lock()
		wakeNow := c.asleep && c.wakeOK
		c.connMu.Unlock()
		if wakeNow {
			return err // typed while asleep: wake it rather than try the rest
		}
	}
	return err
}

// connectVia is a direct ssh to dest running the host's `bridge`, for a host
// whose cove-remote predates the link.
func (c *client) connectVia(dest string, timeout int) error {
	c.upSince = time.Time{}
	time.Sleep(time.Until(c.retryAt))
	slot, err := c.waitBridgeSlot()
	if err != nil {
		return err
	}
	defer func() {
		var uptime time.Duration
		if !c.upSince.IsZero() {
			uptime = time.Since(c.upSince)
		}
		delay := c.backoff.next(uptime)
		c.retryAt = time.Now().Add(delay)
		// Cool down this host slot too: a queue of distinct failing
		// sessions must not take turns spawning ssh at full speed.
		time.AfterFunc(delay, func() { slot.Close() })
	}()
	// No more than maxHandshakes to the host at once, links included.
	hs := handshakeSlot(c.host, c.logln)
	releaseHS := func() {
		if hs != nil {
			hs.Close()
			hs = nil
		}
	}
	defer releaseHS()
	c.connMu.Lock()
	if c.exiting {
		c.connMu.Unlock()
		return errors.New("detaching")
	}
	bridge, err := startLocalBridge(c.sessionLock, slot, c.logf, "-tt", "-e", "none",
		// IPv4 only: a .local name resolves to an IPv6 link-local address
		// first, which can hang for half a minute before falling back.
		"-o", "AddressFamily=inet", "-o", "ForkAfterAuthentication=no",
		"-o", "BatchMode=yes", "-o", fmt.Sprintf("ConnectTimeout=%d", timeout), "-o", "LogLevel=ERROR",
		"-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=4",
		dest, shellQuote(c.remoteBin)+" bridge")
	c.bridge = bridge
	c.connMu.Unlock()
	if err != nil {
		return err
	}
	defer func() {
		bridge.stop()
		bridge.input.Close()
		bridge.output.Close()
		c.connMu.Lock()
		c.bridge = nil
		c.connMu.Unlock()
	}()
	stop := c.watchdog(bridge.stop)
	defer stop()

	r := bufio.NewReaderSize(bridge.output, 256<<10)
	err = waitMarker(r)
	releaseHS()
	if err != nil {
		// ssh closed its stdout, so it's exiting: see whether it never got
		// as far as the host.
		select {
		case <-bridge.done:
			if sshFailed(bridge.err) {
				return unreachableError{dest, err}
			}
		case <-time.After(2 * time.Second):
		}
		return err
	}
	return c.runSession(r, bridge.input, dest)
}

// watchdog drops a connection that has gone silent for too long (a sleeping
// peer, a changed network) by calling kill. Connecting gets longer: over a
// Tailscale relay the ssh handshake alone can take well over 7s, and killing
// it then just starts it over. The returned func stops it.
func (c *client) watchdog(kill func()) func() {
	c.connMu.Lock()
	c.lastRecv = time.Now()
	c.connMu.Unlock()
	stop := make(chan struct{})
	go func() {
		t := time.NewTicker(time.Second)
		defer t.Stop()
		for {
			select {
			case <-stop:
				return
			case <-t.C:
				c.connMu.Lock()
				idle := time.Since(c.lastRecv)
				rtt := c.rtt
				up := c.connected
				c.connMu.Unlock()
				// Pings go every 2s, so a live link is never silent for long;
				// allow for a slow one (3 round trips) before calling it dead.
				// A lossy relay can stall a live TCP link for several seconds;
				// tearing it down then costs a slow reconnect. Sleep is caught
				// separately (the wall-clock jump in ticker).
				limit := max(15*time.Second, 2*time.Second+4*rtt)
				if !up {
					limit = 45 * time.Second
				}
				if idle > limit {
					c.logln("no traffic for %v, dropping the link", idle)
					kill()
					return
				}
			}
		}
	}()
	return func() { close(stop) }
}

// runSession speaks the attach protocol (hello, welcome, then frames) over a
// connection to the session's daemon: a link channel or a direct bridge.
func (c *client) runSession(r *bufio.Reader, out io.Writer, dest string) error {
	fw := &frameWriter{w: out}
	c.outMu.Lock()
	c.h.Resume = c.outOff
	c.outMu.Unlock()
	if err := fw.json(fHello, c.h); err != nil {
		return err
	}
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
	c.logln("connected via %s: %+v", dest, w)
	c.onWelcome(w)

	// Resend whatever input the daemon hasn't got yet.
	c.inMu.Lock()
	if w.InAck > c.inBase {
		drop := min(w.InAck-c.inBase, int64(len(c.inBuf)))
		c.inBuf = c.inBuf[drop:]
		c.inBase += drop
	}
	c.inSent = c.inBase
	c.inMu.Unlock()
	c.connMu.Lock()
	c.fw, c.connected, c.everUp, c.proto, c.route = fw, true, true, w.Proto, dest
	c.asleep, c.waking, c.wakeOK = false, false, false
	c.connMu.Unlock()
	c.upSince = time.Now()
	c.flushInput(fw)
	c.writeMeta()
	c.resetMirror()

	for {
		f, err := readFrame(r)
		if err != nil {
			return err
		}
		c.connMu.Lock()
		c.lastRecv = time.Now()
		c.connMu.Unlock()
		switch f.t {
		case fOutput:
			off, data := u64(f.p)
			c.output(off, data)
		case fInputAck:
			ack, _ := u64(f.p)
			c.inMu.Lock()
			if ack > c.inBase {
				drop := min(ack-c.inBase, int64(len(c.inBuf)))
				c.inBuf = c.inBuf[drop:]
				c.inBase += drop
			}
			c.inMu.Unlock()
		case fPong:
			sent, _ := u64(f.p)
			rtt := time.Since(time.Unix(0, sent))
			c.connMu.Lock()
			if c.rtt == 0 {
				c.rtt = rtt
			} else {
				c.rtt = (7*c.rtt + rtt) / 8
			}
			srtt := c.rtt
			c.connMu.Unlock()
			c.outMu.Lock()
			c.pred.srtt = srtt
			c.outMu.Unlock()
			c.writeMeta()
		case fMeta:
			var m meta
			if json.Unmarshal(f.p, &m) == nil {
				c.connMu.Lock()
				c.meta = m
				c.connMu.Unlock()
				c.writeMeta()
			}
		case fAppend:
			var m fileMsg
			if json.Unmarshal(f.p, &m) == nil {
				c.appendLocal(m)
			}
		case fExit:
			var e struct{ Code int }
			json.Unmarshal(f.p, &e)
			c.finish(e.Code)
			select {} // main stops the bridge and exits
		}
	}
}

func waitMarker(r *bufio.Reader) error {
	var seen []byte
	for {
		b, err := r.ReadByte()
		if err != nil {
			return fmt.Errorf("ssh closed before the bridge was ready: %w (%q)", err, seen)
		}
		seen = append(seen, b)
		if bytes.HasSuffix(seen, []byte(readyMarker)) {
			return nil
		}
		if len(seen) > 64<<10 {
			return errors.New("no ready marker from the bridge")
		}
	}
}

func (c *client) onWelcome(w welcome) {
	c.outMu.Lock()
	defer c.outMu.Unlock()
	var note string
	switch {
	case c.outOff > 0 && w.Created:
		note = "the remote session was gone (did the remote restart?); this is a new one"
		c.inMu.Lock()
		c.inBuf, c.inBase, c.inNext, c.inSent = nil, 0, 0, 0
		c.inMu.Unlock()
	case c.outOff >= 0 && w.From > c.outOff:
		note = fmt.Sprintf("%d bytes of output were lost while disconnected", w.From-c.outOff)
	}
	if note != "" {
		os.Stdout.Write(c.pred.clear())
		fmt.Fprintf(os.Stdout, "\r\n\x1b[2m[cove-remote: %s]\x1b[0m\r\n", note)
	}
	c.outOff = w.From
}

func (c *client) output(off int64, data []byte) {
	c.outMu.Lock()
	defer c.outMu.Unlock()
	end := off + int64(len(data))
	if end <= c.outOff {
		return
	}
	if off < c.outOff {
		data = data[c.outOff-off:]
	}
	os.Stdout.Write(c.pred.wrap(data))
	c.outOff = end
}

// --- Cove integration ---------------------------------------------------------

// writeMeta tells the local Cove what's really running in this termling.
func (c *client) writeMeta() {
	if c.metaPath == "" {
		return
	}
	c.connMu.Lock()
	m := map[string]any{
		"host": c.host, "route": c.route, "session": c.h.Session, "connected": c.connected,
		"rtt_ms": c.rtt.Milliseconds(), "agent": c.meta.Agent, "busy": c.meta.Busy,
		"idle": c.meta.Idle, "cwd": c.meta.Cwd, "pid": c.meta.Pid, "client_pid": os.Getpid(),
	}
	if c.linkState != "" {
		m["link"] = c.linkState
	}
	if !c.connected && c.everUp {
		m["down_since"] = c.downSince.Unix()
	}
	if c.waking {
		m["waking"] = true
	} else if c.asleep {
		m["asleep"] = true
	}
	c.connMu.Unlock()
	c.outMu.Lock()
	m["predict"] = c.pred.enabled
	c.outMu.Unlock()
	b, _ := json.Marshal(m)
	tmp := c.metaPath + ".tmp"
	if os.WriteFile(tmp, b, 0o644) == nil {
		os.Rename(tmp, c.metaPath)
	}
}

func (c *client) removeMeta() {
	if c.metaPath != "" {
		os.Remove(c.metaPath)
	}
}

var appendRe = regexp.MustCompile(`^(notify\.jsonl|commands\.jsonl|(events|mail)/[A-Za-z0-9._-]+\.jsonl)$`)

func (c *client) appendLocal(m fileMsg) {
	if c.coveDir == "" || !appendRe.MatchString(m.Path) {
		return
	}
	if m.Path == "commands.jsonl" {
		if m.Data = c.takeRPC(m.Data); len(m.Data) == 0 {
			return
		}
	}
	p := filepath.Join(c.coveDir, m.Path)
	os.MkdirAll(filepath.Dir(p), 0o755)
	f, err := os.OpenFile(p, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o644)
	if err != nil {
		return
	}
	f.Write(m.Data)
	f.Close()
}

type mirrorState struct {
	mu      sync.Mutex
	stamp   map[string]string
	sentAt  map[string]time.Time
	replies int64
	label   []byte    // the label last sent on this connection
	labelAt time.Time // when the termling's name was last looked up
}

var mirror = mirrorState{stamp: map[string]string{}, sentAt: map[string]time.Time{}}

func (c *client) resetMirror() {
	mirror.mu.Lock()
	mirror.stamp = map[string]string{}
	mirror.sentAt = map[string]time.Time{}
	mirror.replies = -1
	mirror.label = nil
	mirror.labelAt = time.Time{}
	mirror.mu.Unlock()
}

// termlingName is this termling's name on the local Cove board.
func (c *client) termlingName() string {
	b, err := os.ReadFile(filepath.Join(c.coveDir, "state.json"))
	if err != nil {
		return ""
	}
	var st struct {
		Terminals []struct {
			Session string `json:"session"`
			Name    string `json:"name"`
		} `json:"terminals"`
	}
	if json.Unmarshal(b, &st) != nil {
		return ""
	}
	for _, t := range st.Terminals {
		if t.Session == c.h.Session {
			return t.Name
		}
	}
	return ""
}

// sendLabel tells the daemon what the Cove calls this termling, so the
// host's own view of the session (cove-remote windows) wears the same
// nameplate, or that the termling closed. Daemons before protoVersion 3
// ignore it.
func (c *client) sendLabel(closed bool) {
	if c.coveDir == "" {
		return
	}
	name := c.termlingName()
	mirror.mu.Lock()
	mirror.labelAt = time.Now()
	mirror.mu.Unlock()
	if name == "" && !closed {
		return
	}
	b, _ := json.Marshal(label{Name: name, From: "mac", Closed: closed})
	mirror.mu.Lock()
	same := bytes.Equal(b, mirror.label)
	mirror.mu.Unlock()
	if same {
		return
	}
	c.connMu.Lock()
	fw := c.fw
	c.connMu.Unlock()
	if fw == nil {
		return
	}
	if fw.write(fLabel, b) == nil {
		mirror.mu.Lock()
		mirror.label = b
		mirror.mu.Unlock()
		if closed {
			time.Sleep(200 * time.Millisecond) // let ssh carry it before we go
		}
	}
}

// The world files change every second (termlings walk), so they're sent at
// most this often, gzipped: they must never crowd out keystrokes on a thin link.
const worldEvery = 5 * time.Second

func gz(b []byte) []byte {
	var buf bytes.Buffer
	zw := gzip.NewWriter(&buf)
	zw.Write(b)
	zw.Close()
	return buf.Bytes()
}

// mirrorLoop ships the Cove's world (state.json, board.json) and its command
// replies to the remote, so the remote agent's cove MCP sees the live board.
func (c *client) mirrorLoop() {
	if c.coveDir == "" {
		return
	}
	for {
		time.Sleep(150 * time.Millisecond)
		c.connMu.Lock()
		fw := c.fw
		c.connMu.Unlock()
		if fw == nil {
			continue
		}
		mirror.mu.Lock()
		due := time.Since(mirror.labelAt) > 2*time.Second
		mirror.mu.Unlock()
		if due {
			c.sendLabel(false)
		}
		for _, name := range []string{"state.json", "board.json"} {
			p := filepath.Join(c.coveDir, name)
			st, err := os.Stat(p)
			if err != nil {
				continue
			}
			stamp := fmt.Sprint(st.ModTime().UnixNano(), st.Size())
			mirror.mu.Lock()
			skip := mirror.stamp[name] == stamp || time.Since(mirror.sentAt[name]) < worldEvery
			mirror.mu.Unlock()
			if skip {
				continue
			}
			data, err := os.ReadFile(p)
			if err != nil {
				continue
			}
			msg := fileMsg{Path: name, Data: data}
			c.connMu.Lock()
			proto := c.proto
			c.connMu.Unlock()
			if proto >= 2 {
				msg.Data, msg.Gz = gz(data), true
			}
			if fw.json(fPut, msg) != nil {
				continue
			}
			mirror.mu.Lock()
			mirror.stamp[name] = stamp
			mirror.sentAt[name] = time.Now()
			mirror.mu.Unlock()
		}
		p := filepath.Join(c.coveDir, "replies.jsonl")
		st, err := os.Stat(p)
		if err != nil {
			continue
		}
		mirror.mu.Lock()
		off := mirror.replies
		mirror.mu.Unlock()
		size := st.Size()
		if off == size {
			continue
		}
		replace := off < 0 || size < off
		if replace {
			off = max(0, size-(64<<10)) // recent replies are all anyone waits on
		}
		f, err := os.Open(p)
		if err != nil {
			continue
		}
		data := make([]byte, size-off)
		n, _ := f.ReadAt(data, off)
		f.Close()
		if fw.json(fPut, fileMsg{Path: "replies.jsonl", Data: data[:n], Append: !replace}) == nil {
			mirror.mu.Lock()
			mirror.replies = off + int64(n)
			mirror.mu.Unlock()
			if replace {
				c.resendRPC()
			}
		}
	}
}
