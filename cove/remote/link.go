package main

// The link: one process per host on this machine, holding the one ssh
// connection to it (`ssh -tt host cove-remote mux`, see mux.go). Every
// attach, ls, kill, upgrade and send for the host asks the link for a channel
// over its local socket instead of dialing ssh itself, so a network change
// costs one handshake per host rather than one per window, and the host's
// sshd (MaxStartups) never sees a stampede.
//
// The link reconnects on its own: exponential backoff with full jitter, a
// health probe (pings over the mux; silence means dead), and an immediate
// probe when the OS says the network changed or the clock jumped (the Mac
// slept). While it's down, clients wait on it, shown as reconnecting; none of
// them dial. At most maxHandshakes ssh handshakes to a host are in flight at
// once, across every process (a link, and attaches falling back to a host
// whose cove-remote predates the mux).
//
// Clients speak to it over a unix socket: a json request line, then json
// status lines (linkStatus) until "open", then the channel's bytes. Started on
// demand by the first client (spawnLink), it exits after linkIdle without one.
//
//	cove-remote link [--remote-bin P] HOST     the link itself (started for you)
//	cove-remote link-ctl HOST status|reconnect|pause|resume

import (
	"bufio"
	"bytes"
	"crypto/sha256"
	"encoding/binary"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"math/rand/v2"
	"net"
	"os"
	"os/exec"
	"os/signal"
	"path/filepath"
	"strings"
	"sync"
	"syscall"
	"time"
)

const (
	linkIdle      = 10 * time.Minute // no clients for this long: the link exits
	maxHandshakes = 2                // ssh handshakes in flight to one host
	backoffBase   = time.Second
	backoffCap    = 60 * time.Second
	stableUptime  = 30 * time.Second // up this long and the backoff starts over
	pingEvery     = 3 * time.Second
	legacyFor     = 10 * time.Minute // how long a "host has no mux" verdict stands
)

// linkReq is a client's request line.
type linkReq struct {
	Kind string   `json:"kind"` // bridge, exec, status, ctl
	Cmd  string   `json:"cmd,omitempty"`
	Args []string `json:"args,omitempty"`
	Wake bool     `json:"wake,omitempty"` // an explicit attach or a keystroke: may wake a sleeping host
	Pid  int      `json:"pid,omitempty"`
}

// linkStatus is what the link tells a waiting client.
type linkStatus struct {
	State   string `json:"state"` // connecting, down, asleep, waking, paused, open, legacy, failed
	Detail  string `json:"detail,omitempty"`
	Route   string `json:"route,omitempty"`
	RetryMs int64  `json:"retry_ms,omitempty"`
	// for status requests
	Host       string `json:"host,omitempty"`
	Pid        int    `json:"pid,omitempty"`
	Channels   int    `json:"channels,omitempty"`
	Clients    int    `json:"clients,omitempty"`
	Handshakes int    `json:"handshakes,omitempty"`
	Connects   int    `json:"connects,omitempty"`
	RttMs      int64  `json:"rtt_ms,omitempty"`
	UpForS     int64  `json:"up_for_s,omitempty"`
}

// --- where a host's link lives -------------------------------------------------

func linkDir() string { return filepath.Join(os.Getenv("HOME"), ".cache", "cove-link") }

func hostKey(host string) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(strings.ToLower(host))))[:16]
}

// linkID names the link for host running remoteBin there.
func linkID(host, remoteBin string) string {
	return fmt.Sprintf("%x", sha256.Sum256([]byte(strings.ToLower(host)+"\n"+remoteBin)))[:16]
}

// linkSock is the link's socket path; a unix socket path must stay short
// (104 bytes on macOS), so a long HOME's goes under /tmp instead.
func linkSock(id string) string {
	p := filepath.Join(linkDir(), id+".sock")
	if len(p) < 100 {
		return p
	}
	d := fmt.Sprintf("/tmp/cove-link-%d", os.Getuid())
	os.MkdirAll(d, 0o700)
	return filepath.Join(d, fmt.Sprintf("%x", sha256.Sum256([]byte(p)))[:16]+".sock")
}

// handshakeSlot takes one of host's maxHandshakes slots, waiting while all are
// busy. Hold it from starting ssh until the far end answers (or ssh fails).
func handshakeSlot(host string, logf func(string, ...any)) *os.File {
	dir := linkDir()
	os.MkdirAll(dir, 0o700)
	told := false
	for {
		for i := 0; i < maxHandshakes; i++ {
			f, err := lockBridgeFile(filepath.Join(dir, fmt.Sprintf("hs-%s-%d", hostKey(host), i)), syscall.LOCK_NB)
			if err == nil {
				return f
			}
			if !errors.Is(err, syscall.EWOULDBLOCK) {
				return nil // can't lock at all: don't block the connection on it
			}
		}
		if !told && logf != nil {
			logf("%d handshakes to %s already in flight; waiting", maxHandshakes, host)
			told = true
		}
		time.Sleep(100*time.Millisecond + rand.N(200*time.Millisecond))
	}
}

// fullJitter is the delay before retry n (0 = the first after a drop).
func fullJitter(n int) time.Duration {
	ceil := backoffCap
	if n < 16 {
		ceil = min(backoffCap, backoffBase<<n)
	}
	return rand.N(ceil)
}

// --- the link process -------------------------------------------------------------

type linkd struct {
	host, remoteBin, id string
	logf                *os.File

	mu         sync.Mutex
	changed    chan struct{} // closed and replaced on every state change
	state      string
	detail     string
	route      string
	mux        *muxConn
	kill       func() // drop the current ssh
	retryAt    time.Time
	upSince    time.Time
	rtt        time.Duration
	clients    int
	lastClient time.Time
	paused     bool
	legacyAt   time.Time
	wakeWanted bool
	failedAt   time.Time // when the last connection attempt failed
	handshakes int
	connects   int
	probeAt    time.Time // a network change asked for a probe at this time

	kick chan struct{} // retry now
}

func (l *linkd) logln(format string, a ...any) {
	fmt.Fprintf(l.logf, time.Now().Format("15:04:05.000 ")+format+"\n", a...)
}

// setState changes the state and wakes every waiting client. l.mu held.
func (l *linkd) setState(state, detail string) {
	l.state, l.detail = state, detail
	close(l.changed)
	l.changed = make(chan struct{})
}

func (l *linkd) kickNow() {
	select {
	case l.kick <- struct{}{}:
	default:
	}
}

func runLink(args []string) error {
	fs := flag.NewFlagSet("link", flag.ExitOnError)
	remoteBin := fs.String("remote-bin", "", "cove-remote path on the host")
	fs.Parse(args)
	if fs.NArg() != 1 {
		return errors.New("usage: cove-remote link [--remote-bin P] HOST")
	}
	host := fs.Arg(0)
	if *remoteBin == "" {
		*remoteBin = remoteBinFor(host)
	}
	l := &linkd{host: host, remoteBin: *remoteBin, id: linkID(host, *remoteBin), changed: make(chan struct{}),
		state: "connecting", kick: make(chan struct{}, 1), lastClient: time.Now()}
	dir := linkDir()
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	lock, err := lockBridgeFile(filepath.Join(dir, l.id+".lock"), syscall.LOCK_NB)
	if err != nil {
		return nil // another link has this host
	}
	defer lock.Close()
	logPath := filepath.Join(dir, l.id+".log")
	if st, err := os.Stat(logPath); err == nil && st.Size() > 4<<20 {
		os.Rename(logPath, logPath+".old")
	}
	l.logf, _ = os.OpenFile(logPath, os.O_CREATE|os.O_WRONLY|os.O_APPEND, 0o600)
	if l.logf == nil {
		l.logf, _ = os.Open(os.DevNull)
	}
	os.WriteFile(filepath.Join(dir, l.id+".pid"), []byte(fmt.Sprint(os.Getpid())), 0o600)
	sock := linkSock(l.id)
	os.Remove(sock) // we hold the lock: any socket there is a dead link's
	ln, err := net.Listen("unix", sock)
	if err != nil {
		return err
	}
	l.logln("link %d for %s (remote %s) on %s", os.Getpid(), host, *remoteBin, sock)
	sigs := make(chan os.Signal, 2)
	signal.Notify(sigs, syscall.SIGTERM, syscall.SIGINT, syscall.SIGHUP, syscall.SIGUSR2)
	signal.Ignore(syscall.SIGPIPE)
	// SIGUSR1: the network changed (for tests and tools; the OS feed is watchNetwork).
	usr1 := make(chan os.Signal, 1)
	signal.Notify(usr1, syscall.SIGUSR1)
	go func() {
		for range usr1 {
			l.networkChanged("SIGUSR1")
		}
	}()
	go func() {
		s := <-sigs
		// SIGUSR2 (a hot upgrade) too: clients reconnect to a fresh link,
		// on the new binary, at the byte they reached.
		l.logln("exiting on %v", s)
		l.shutdown(ln)
	}()
	go l.watch()
	go watchNetwork(func(what string) { l.networkChanged(what) })
	go l.connectLoop()
	go func() {
		for range time.Tick(15 * time.Second) {
			l.mu.Lock()
			idle := l.clients == 0 && time.Since(l.lastClient) > linkIdle && (l.mux == nil || l.mux.channels() == 0)
			l.mu.Unlock()
			if idle {
				l.logln("no clients for %v, exiting", linkIdle)
				l.shutdown(ln)
			}
		}
	}()
	for {
		c, err := ln.Accept()
		if err != nil {
			return err
		}
		go l.serveClient(c)
	}
}

func (l *linkd) shutdown(ln net.Listener) {
	ln.Close()
	l.mu.Lock()
	if l.kill != nil {
		l.kill()
	}
	l.mu.Unlock()
	os.Exit(0)
}

// networkChanged probes the link at once (a dead one is dropped within a few
// seconds instead of after the ping timeout) and ends any backoff wait: one
// immediate reconnect, however many events the change fires.
func (l *linkd) networkChanged(what string) {
	l.mu.Lock()
	defer l.mu.Unlock()
	if time.Since(l.probeAt) < 2*time.Second {
		return // one burst of route messages is one change
	}
	l.probeAt = time.Now()
	l.logln("network changed (%s): probing", what)
	if l.mux != nil {
		go l.mux.writeFrame(mPing, 0, nowBytes()) // a dead link's write may block until it's killed
	} else {
		l.kickNow()
	}
}

func nowBytes() []byte {
	b := make([]byte, 8)
	binary.BigEndian.PutUint64(b, uint64(time.Now().UnixNano()))
	return b
}

// watch pings the host and drops a link that has gone quiet: after a network
// change or a sleep sooner, since the old TCP connection is then likely dead.
func (l *linkd) watch() {
	last := time.Now().Round(0)
	var pinged time.Time
	for range time.Tick(time.Second) {
		if now := time.Now().Round(0); now.Sub(last) > 5*time.Second {
			l.networkChanged(fmt.Sprintf("woke after %v", now.Sub(last).Round(time.Second)))
		}
		last = time.Now().Round(0)
		l.mu.Lock()
		m, kill, rtt, probeAt := l.mux, l.kill, l.rtt, l.probeAt
		l.mu.Unlock()
		if m == nil {
			continue
		}
		heard := time.Unix(0, m.lastRecv.Load())
		quiet := time.Since(heard)
		limit := max(15*time.Second, 2*time.Second+4*rtt)
		probing := heard.Before(probeAt)
		if probing && time.Since(probeAt) > max(3*time.Second, 3*rtt) {
			l.logln("no answer to the probe in %v: reconnecting", time.Since(probeAt).Round(time.Millisecond))
			kill()
		} else if quiet > limit {
			l.logln("no traffic for %v, dropping the link", quiet.Round(time.Second))
			kill()
		} else if time.Since(pinged) >= pingEvery-100*time.Millisecond {
			pinged = time.Now()
			go m.writeFrame(mPing, 0, nowBytes())
		}
	}
}

func (l *linkd) connectLoop() {
	tries := 0
	for {
		l.mu.Lock()
		for l.paused {
			l.setState("paused", "")
			ch := l.changed
			l.mu.Unlock()
			select {
			case <-ch:
			case <-l.kick:
			}
			l.mu.Lock()
		}
		idle := l.clients == 0
		wake := l.state == "asleep" && l.wakeWanted
		l.mu.Unlock()
		if idle && tries > 0 {
			// Nobody is waiting: don't keep dialing a host no one is looking at.
			l.mu.Lock()
			l.setState("down", "idle")
			ch := l.changed
			l.mu.Unlock()
			select {
			case <-l.kick:
			case <-ch:
			case <-time.After(time.Minute):
			}
			continue
		}
		if wake {
			l.wakeHost()
		}
		uptime, err := l.connect()
		if uptime >= stableUptime {
			tries = 0
		}
		l.mu.Lock()
		l.failedAt = time.Now()
		if l.paused {
			l.mu.Unlock()
			continue // held down on purpose: no retry, no backoff
		}
		if l.state == "legacy" {
			l.mu.Unlock()
			select {
			case <-l.kick:
			case <-time.After(legacyFor):
			}
			continue
		}
		delay := fullJitter(tries)
		tries++
		l.retryAt = time.Now().Add(delay)
		state := "down"
		if l.asleepErr(err, uptime) {
			state = "asleep"
		}
		msg := ""
		if err != nil {
			msg = err.Error()
		}
		l.setState(state, msg)
		wakeNow := state == "asleep" && l.wakeWanted
		l.mu.Unlock()
		l.logln("link down (%v up): %v; retry in %v", uptime.Round(time.Millisecond), err, delay.Round(time.Millisecond))
		if wakeNow {
			continue
		}
		select {
		case <-time.After(delay):
		case <-l.kick:
		}
	}
}

// asleepErr: ssh never reached a host that has a wake command.
func (l *linkd) asleepErr(err error, uptime time.Duration) bool {
	var ue unreachableError
	return err != nil && uptime == 0 && errors.As(err, &ue) && wakeCommand(l.host) != ""
}

func (l *linkd) wakeHost() {
	l.mu.Lock()
	l.wakeWanted = false
	l.setState("waking", "")
	l.mu.Unlock()
	l.logln("running %s's wake command", l.host)
	began := time.Now()
	err := runWake(l.host, l.logf)
	l.logln("wake finished after %v: %v", time.Since(began).Round(time.Second), err)
	if err != nil {
		l.mu.Lock()
		l.setState("asleep", "wake failed: "+err.Error())
		l.mu.Unlock()
	}
}

var errNoMux = errors.New("the host's cove-remote has no mux (older build)")

// connect tries each route, and on success serves the mux until it drops. It
// returns how long the link was up (0: never) and why it ended.
func (l *linkd) connect() (time.Duration, error) {
	var err error
	rs := routes(l.host)
	l.mu.Lock()
	if l.state != "waking" {
		l.setState("connecting", "")
	}
	l.mu.Unlock()
	for i, dest := range rs {
		timeout := 20
		if i < len(rs)-1 {
			timeout = 4 // a LAN name that doesn't answer (we're elsewhere) fails over fast
		}
		var up time.Duration
		up, err = l.connectVia(dest, timeout)
		if up > 0 || errors.Is(err, errNoMux) {
			return up, err
		}
		l.logln("route %s failed: %v", dest, err)
	}
	return 0, err
}

func (l *linkd) connectVia(dest string, timeout int) (time.Duration, error) {
	slot := handshakeSlot(l.host, l.logln)
	release := func() {
		if slot != nil {
			slot.Close()
			slot = nil
		}
	}
	defer release()
	cmd := exec.Command("ssh", "-tt", "-e", "none",
		// IPv4 only: a .local name resolves to an IPv6 link-local address
		// first, which can hang for half a minute before falling back.
		"-o", "AddressFamily=inet", "-o", "ForkAfterAuthentication=no",
		"-o", "BatchMode=yes", "-o", fmt.Sprintf("ConnectTimeout=%d", timeout), "-o", "LogLevel=ERROR",
		"-o", "ServerAliveInterval=5", "-o", "ServerAliveCountMax=4",
		dest, shellQuote(l.remoteBin)+" mux")
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true}
	in, err := cmd.StdinPipe()
	if err != nil {
		return 0, err
	}
	out, err := cmd.StdoutPipe()
	if err != nil {
		return 0, err
	}
	var stderr bytes.Buffer
	cmd.Stderr = io.MultiWriter(&stderr, l.logf)
	if err := cmd.Start(); err != nil {
		return 0, err
	}
	l.mu.Lock()
	l.handshakes++
	var once sync.Once
	kill := func() { once.Do(func() { cmd.Process.Kill(); in.Close() }) }
	l.kill = kill
	l.mu.Unlock()
	done := make(chan error, 1)
	go func() { done <- cmd.Wait() }()
	defer func() {
		kill()
		l.mu.Lock()
		l.kill, l.mux = nil, nil
		l.mu.Unlock()
	}()
	// The handshake: until the mux says it's ready. ssh's ConnectTimeout
	// bounds the TCP connect; this bounds the rest (a stalled key exchange).
	hsTimer := time.AfterFunc(time.Duration(timeout)*time.Second+30*time.Second, kill)
	began := time.Now()
	r := bufio.NewReaderSize(out, 256<<10)
	seen, merr := readUntil(r, muxReadyMarker)
	hsTimer.Stop()
	release()
	if merr != nil {
		var werr error
		select {
		case werr = <-done:
		case <-time.After(2 * time.Second):
			kill()
			werr = <-done
		}
		text := string(seen) + stderr.String()
		switch {
		case sshFailed(werr):
			return 0, unreachableError{dest, fmt.Errorf("%v %s", werr, strings.TrimSpace(stderr.String()))}
		case strings.Contains(text, "usage:") && strings.Contains(text, "cove-remote"):
			l.mu.Lock()
			l.legacyAt = time.Now()
			l.setState("legacy", "")
			l.mu.Unlock()
			l.logln("%s: %v", dest, errNoMux)
			return 0, errNoMux
		}
		return 0, fmt.Errorf("ssh %s ended before the mux was ready: %v %q", dest, werr, text)
	}
	m := newMuxConn(r, in)
	m.onPong = func(p []byte) {
		sent, _ := u64(p)
		rtt := time.Since(time.Unix(0, sent))
		l.mu.Lock()
		if l.rtt == 0 {
			l.rtt = rtt
		} else {
			l.rtt = (7*l.rtt + rtt) / 8
		}
		l.mu.Unlock()
	}
	l.mu.Lock()
	l.mux, l.route, l.upSince = m, dest, time.Now()
	l.connects++
	l.wakeWanted = false
	l.setState("open", "")
	l.mu.Unlock()
	l.logln("up via %s (handshake %v)", dest, time.Since(began).Round(time.Millisecond))
	m.writeFrame(mPing, 0, nowBytes())
	err = m.run()
	up := time.Since(began)
	if up <= 0 {
		up = time.Nanosecond
	}
	return up, err
}

// readUntil reads up to marker, returning what came before it.
func readUntil(r *bufio.Reader, marker string) ([]byte, error) {
	var seen []byte
	for {
		b, err := r.ReadByte()
		if err != nil {
			return seen, fmt.Errorf("ssh closed before the far end was ready: %w", err)
		}
		seen = append(seen, b)
		if bytes.HasSuffix(seen, []byte(marker)) {
			return seen[:len(seen)-len(marker)], nil
		}
		if len(seen) > 64<<10 {
			return seen, errors.New("no ready marker from the host")
		}
	}
}

// --- clients ------------------------------------------------------------------------

func (l *linkd) snapshot() linkStatus {
	st := linkStatus{State: l.state, Detail: l.detail, Route: l.route}
	if l.state == "down" || l.state == "asleep" {
		st.RetryMs = max(0, time.Until(l.retryAt).Milliseconds())
	}
	return st
}

func writeStatus(c net.Conn, st linkStatus) error {
	b, _ := json.Marshal(st)
	_, err := c.Write(append(b, '\n'))
	return err
}

func (l *linkd) serveClient(c net.Conn) {
	defer c.Close()
	r := bufio.NewReaderSize(c, 64<<10)
	c.SetReadDeadline(time.Now().Add(10 * time.Second))
	line, err := r.ReadBytes('\n')
	c.SetReadDeadline(time.Time{})
	var req linkReq
	if err != nil || json.Unmarshal(line, &req) != nil {
		return
	}
	switch req.Kind {
	case "status":
		l.mu.Lock()
		st := l.snapshot()
		st.Host, st.Pid, st.Clients, st.Handshakes, st.Connects = l.host, os.Getpid(), l.clients, l.handshakes, l.connects
		st.RttMs = l.rtt.Milliseconds()
		if l.mux != nil {
			st.Channels = l.mux.channels()
			st.UpForS = int64(time.Since(l.upSince).Seconds())
		}
		l.mu.Unlock()
		writeStatus(c, st)
		return
	case "ctl":
		l.mu.Lock()
		switch req.Cmd {
		case "pause":
			l.paused = true
			if l.kill != nil {
				l.kill()
			}
		case "resume":
			l.paused = false
			l.setState("connecting", "")
			l.kickNow()
		case "reconnect":
			if l.kill != nil {
				l.kill()
			}
			if l.state == "legacy" { // maybe the host has been upgraded: look again
				l.legacyAt = time.Time{}
				l.setState("connecting", "")
			}
			l.kickNow()
		}
		l.logln("ctl %s", req.Cmd)
		st := l.snapshot()
		l.mu.Unlock()
		writeStatus(c, st)
		return
	case "bridge", "exec":
	default:
		writeStatus(c, linkStatus{State: "failed", Detail: "unknown request " + req.Kind})
		return
	}

	l.mu.Lock()
	l.clients++
	l.lastClient = time.Now()
	if req.Wake {
		l.wakeWanted = true
	}
	asked := time.Now()
	if l.state == "legacy" && time.Since(l.legacyAt) > legacyFor {
		l.setState("connecting", "")
		l.kickNow() // time to see whether the host has been upgraded
	}
	if l.mux == nil && (l.state == "down" || l.state == "asleep") && (req.Kind == "exec" || req.Wake || l.detail == "idle") {
		l.kickNow() // someone asked just now: don't make them wait out the backoff
	}
	l.mu.Unlock()
	defer func() {
		l.mu.Lock()
		l.clients--
		l.lastClient = time.Now()
		l.mu.Unlock()
	}()

	// A client that goes away while waiting must not hold a channel open.
	// It sends nothing until it sees "open", so the first byte or EOF ends this.
	gone := make(chan struct{})
	go func() { r.Peek(1); close(gone) }()

	var last linkStatus
	var ch *muxChan
	for {
		l.mu.Lock()
		st, m, changed, failedAt := l.snapshot(), l.mux, l.changed, l.failedAt
		l.mu.Unlock()
		if st.State == "open" && m != nil {
			o := muxOpen{Kind: req.Kind, Cmd: req.Cmd, Args: req.Args}
			if ch, err = m.open(o); err == nil {
				if writeStatus(c, st) != nil {
					ch.Close()
					return
				}
				break
			}
		}
		if st.State == "legacy" || st.State == "paused" && req.Kind == "exec" {
			writeStatus(c, st)
			return
		}
		// A command doesn't wait out retries: one attempt made since it asked
		// (and a wake, if it may wake the host) is its answer, as one ssh was.
		if req.Kind == "exec" && failedAt.After(asked) && (st.State == "down" ||
			st.State == "asleep" && (!req.Wake || strings.HasPrefix(st.Detail, "wake failed"))) {
			writeStatus(c, linkStatus{State: "failed", Detail: st.Detail})
			return
		}
		if st.State != last.State || st.Detail != last.Detail || (st.RetryMs > 0) != (last.RetryMs > 0) {
			if writeStatus(c, st) != nil {
				return
			}
			last = st
		}
		select {
		case <-changed:
		case <-gone:
			if _, err := r.Peek(1); err != nil {
				return
			}
			gone = nil // it wrote early: fine, keep waiting
		case <-time.After(5 * time.Second):
		}
	}
	if req.Kind == "exec" {
		l.pumpExec(c, ch) // nothing to send it; we only read
		ch.Close()
		return
	}
	if gone != nil { // the client's hello is on its way: then r is ours alone
		select {
		case <-gone:
		case <-ch.gone:
			c.Close()
			<-gone
		}
	}
	// The bridge: bytes both ways until either end closes.
	go func() {
		io.Copy(ch, r)
		ch.Close()
	}()
	io.Copy(c, ch)
	ch.Close()
}

// exec channels reach the client as frames: eOut chunks, then one eExit.
const (
	eOut  = 1
	eExit = 2
)

func (l *linkd) pumpExec(c net.Conn, ch *muxChan) {
	fw := &frameWriter{w: c}
	buf := make([]byte, 32<<10)
	for {
		n, err := ch.Read(buf)
		if n > 0 {
			if fw.write(eOut, buf[:n]) != nil {
				return
			}
		}
		if err != nil {
			break
		}
	}
	fw.json(eExit, ch.closed())
}
