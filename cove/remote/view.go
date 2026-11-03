package main

// `cove-remote view SESSION` runs on the session's own host and shows it in
// the terminal it runs in: a second client of the daemon, beside the Mac's
// termling. Both see every byte and both can type. It talks to the daemon's
// socket directly (no ssh, no prediction) and reconnects at the byte it
// reached when the daemon upgrades. It sets the terminal's title to the
// Mac's nameplate, `name @ mac`, and keeps the program's own titles out.

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"os/signal"
	"path/filepath"
	"sort"
	"strconv"
	"strings"
	"sync"
	"syscall"
	"time"

	"golang.org/x/term"
)

// sessionLabel is what the Mac calls a session: the label its termling sent,
// else its name in the mirrored Cove state, else nothing.
func sessionLabel(sess string) label {
	dir := sessionDir(sess)
	var l label
	if b, err := os.ReadFile(filepath.Join(dir, "label.json")); err == nil && json.Unmarshal(b, &l) == nil && l.Name != "" {
		return l
	}
	l = label{}
	if b, err := os.ReadFile(filepath.Join(dir, "cove", "state.json")); err == nil {
		var st struct {
			Terminals []struct {
				Session string `json:"session"`
				Name    string `json:"name"`
			} `json:"terminals"`
		}
		if json.Unmarshal(b, &st) == nil {
			for _, t := range st.Terminals {
				if t.Session == sess {
					l.Name = t.Name
				}
			}
		}
	}
	return l
}

func titleFor(sess string, l label) string {
	name := l.Name
	if name == "" {
		name = sess
	}
	from := l.From
	if from == "" {
		from = "mac"
	}
	return name + " @ " + from
}

type viewer struct {
	sess   string
	h      hello
	outMu  sync.Mutex
	outOff int64
	title  string
	osc    oscFilter

	inMu   sync.Mutex
	inBuf  []byte
	inBase int64
	inNext int64
	sent   int64 // how far this connection has sent
	upAt   time.Time

	connMu sync.Mutex
	fw     *frameWriter
}

func runView(args []string) error {
	fs := flag.NewFlagSet("view", flag.ExitOnError)
	replay := fs.Int64("replay", 1<<20, "bytes of history to replay")
	fs.Parse(args)
	sess := fs.Arg(0)
	if sess == "" {
		var err error
		if sess, err = pickSession(); err != nil {
			return err
		}
	}
	if !sessionRe.MatchString(sess) {
		return fmt.Errorf("bad session name %q", sess)
	}
	if _, proto, _ := sessionDaemon(sess); proto < 3 {
		// An old daemon serves one client at a time: viewing would kick the
		// Mac off (and it would kick us back).
		return fmt.Errorf("session %s has an old daemon that can't be shared; `cove-remote upgrade HOST --shim %s` (from the Mac) or `cove-remote local-upgrade --shim %s` (here) fronts it", sess, sess, sess)
	}
	host, _ := os.Hostname()
	v := &viewer{sess: sess, outOff: -1}
	v.h = hello{Session: sess, Client: fmt.Sprintf("view-%s-%d-%d", strings.Split(host, ".")[0], os.Getpid(), time.Now().UnixNano()),
		Resume: -1, Replay: *replay, Viewer: true}
	if w, h, err := term.GetSize(1); err == nil {
		v.h.Cols, v.h.Rows = w, h
	}
	var old *term.State
	if term.IsTerminal(0) {
		var err error
		if old, err = term.MakeRaw(0); err != nil {
			return err
		}
	}
	restore := func() {
		if old != nil {
			term.Restore(0, old)
		}
	}
	v.setTitle(titleFor(sess, sessionLabel(sess)))
	sigs := make(chan os.Signal, 4)
	signal.Notify(sigs, syscall.SIGWINCH, syscall.SIGHUP, syscall.SIGTERM, syscall.SIGINT)
	exit := make(chan int, 1)
	go func() {
		for s := range sigs {
			if s == syscall.SIGWINCH {
				if w, h, err := term.GetSize(1); err == nil {
					v.h.Cols, v.h.Rows = w, h
					v.send(func(fw *frameWriter) { fw.json(fResize, map[string]int{"cols": w, "rows": h}) })
				}
				continue
			}
			exit <- 0 // the window closed: just stop looking
		}
	}()
	go v.readStdin(exit)
	go func() {
		down := time.Time{}
		for {
			code, err := v.connectOnce()
			if err == nil {
				exit <- code
				return
			}
			if down.IsZero() || v.upAt.After(down) {
				down = time.Now() // down since this moment, not since the last outage
			}
			if _, statErr := os.Stat(sessionDir(sess)); statErr != nil || time.Since(down) > 30*time.Second {
				v.outMu.Lock()
				fmt.Fprintf(os.Stdout, "\r\n\x1b[2m[cove-remote: session %s is gone: %v]\x1b[0m\r\n", sess, err)
				v.outMu.Unlock()
				exit <- 1
				return
			}
			time.Sleep(100 * time.Millisecond)
		}
	}()
	code := <-exit
	restore()
	os.Exit(code)
	return nil
}

func (v *viewer) send(f func(fw *frameWriter)) {
	v.connMu.Lock()
	fw := v.fw
	v.connMu.Unlock()
	if fw != nil {
		f(fw)
	}
}

func (v *viewer) setTitle(t string) {
	v.outMu.Lock()
	defer v.outMu.Unlock()
	if t == v.title {
		return
	}
	v.title = t
	fmt.Fprintf(os.Stdout, "\x1b]2;%s\x07", t)
}

func (v *viewer) readStdin(exit chan int) {
	buf := make([]byte, 32<<10)
	for {
		n, err := os.Stdin.Read(buf)
		if n > 0 {
			v.inMu.Lock()
			v.inBuf = append(v.inBuf, buf[:n]...)
			v.inNext += int64(n)
			v.inMu.Unlock()
			v.connMu.Lock()
			fw := v.fw
			v.connMu.Unlock()
			if fw != nil {
				v.flushInput(fw, false)
			}
		}
		if err != nil {
			if err == io.EOF {
				exit <- 0
			}
			return
		}
	}
}

// flushInput sends what the daemon hasn't acked; all of it after a reconnect.
func (v *viewer) flushInput(fw *frameWriter, all bool) {
	v.inMu.Lock()
	defer v.inMu.Unlock()
	if len(v.inBuf) == 0 {
		return
	}
	// Input is acked within a round trip on the local socket, so resending
	// everything unacked on each keystroke would repeat; send only the tail.
	from := v.inNext - int64(len(v.inBuf))
	data := v.inBuf
	if !all && v.sent > from {
		data = v.inBuf[v.sent-from:]
		from = v.sent
	}
	if len(data) == 0 {
		return
	}
	if fw.offset(fInput, from, data) == nil {
		v.sent = v.inNext
	}
}

func (v *viewer) connectOnce() (int, error) {
	c, err := net.Dial("unix", filepath.Join(sessionDir(v.sess), "sock"))
	if err != nil {
		return 0, err
	}
	defer c.Close()
	fw := &frameWriter{w: c}
	v.outMu.Lock()
	v.h.Resume = v.outOff
	v.outMu.Unlock()
	if err := fw.json(fHello, v.h); err != nil {
		return 0, err
	}
	r := bufio.NewReaderSize(c, 256<<10)
	f, err := readFrame(r)
	if err != nil {
		return 0, err
	}
	if f.t != fWelcome {
		return 0, errors.New("expected welcome")
	}
	var w welcome
	if err := json.Unmarshal(f.p, &w); err != nil {
		return 0, err
	}
	if w.Proto < 3 {
		return 0, errors.New("old daemon")
	}
	v.outMu.Lock()
	if v.outOff >= 0 && w.From > v.outOff {
		fmt.Fprintf(os.Stdout, "\r\n\x1b[2m[cove-remote: %d bytes of output were lost]\x1b[0m\r\n", w.From-v.outOff)
	}
	v.outOff = w.From
	v.outMu.Unlock()
	v.inMu.Lock()
	if w.InAck > v.inBase {
		drop := min(w.InAck-v.inBase, int64(len(v.inBuf)))
		v.inBuf = v.inBuf[drop:]
		v.inBase += drop
	}
	v.sent = v.inBase
	v.inMu.Unlock()
	v.connMu.Lock()
	v.fw = fw
	v.connMu.Unlock()
	v.upAt = time.Now()
	defer func() {
		v.connMu.Lock()
		v.fw = nil
		v.connMu.Unlock()
	}()
	v.flushInput(fw, true)
	for {
		f, err := readFrame(r)
		if err != nil {
			return 0, err
		}
		switch f.t {
		case fOutput:
			off, data := u64(f.p)
			v.outMu.Lock()
			if end := off + int64(len(data)); end > v.outOff {
				if off < v.outOff {
					data = data[v.outOff-off:]
				}
				os.Stdout.Write(v.osc.filter(data))
				v.outOff = end
			}
			v.outMu.Unlock()
		case fInputAck:
			ack, _ := u64(f.p)
			v.inMu.Lock()
			if ack > v.inBase {
				drop := min(ack-v.inBase, int64(len(v.inBuf)))
				v.inBuf = v.inBuf[drop:]
				v.inBase += drop
			}
			v.inMu.Unlock()
		case fLabel:
			var l label
			if json.Unmarshal(f.p, &l) == nil {
				v.setTitle(titleFor(v.sess, l))
			}
		case fExit:
			var e struct{ Code int }
			json.Unmarshal(f.p, &e)
			return e.Code, nil
		}
	}
}

// oscFilter drops OSC 0/1/2 (title) sequences from the stream, across chunk
// boundaries, so the window keeps the Mac's nameplate.
type oscFilter struct {
	state int    // 0 text, 1 after ESC, 2 in OSC (deciding), 3 dropping, 4 dropping after ESC
	held  []byte // an OSC we haven't decided on yet
}

func (o *oscFilter) filter(b []byte) []byte {
	out := make([]byte, 0, len(b))
	for _, c := range b {
		switch o.state {
		case 0:
			if c == 0x1b {
				o.state = 1
				continue
			}
			out = append(out, c)
		case 1:
			if c == ']' {
				o.state, o.held = 2, append(o.held[:0], 0x1b, ']')
				continue
			}
			out = append(out, 0x1b)
			if c == 0x1b {
				continue
			}
			o.state = 0
			out = append(out, c)
		case 2:
			o.held = append(o.held, c)
			if c >= '0' && c <= '9' && len(o.held) <= 6 {
				continue
			}
			num := string(o.held[2 : len(o.held)-1])
			if c == ';' && (num == "0" || num == "1" || num == "2") {
				o.state, o.held = 3, o.held[:0]
				continue
			}
			out = append(out, o.held...)
			o.held = o.held[:0]
			o.state = 0
			if c == 0x1b { // an ESC right after "ESC ]": start over
				out = out[:len(out)-1]
				o.state = 1
			}
		case 3:
			if c == 0x07 {
				o.state = 0
			} else if c == 0x1b {
				o.state = 4
			}
		case 4:
			if c == '\\' {
				o.state = 0
			} else if c != 0x1b {
				o.state = 3
			}
		}
	}
	return out
}

// pickSession lists the viewable sessions and asks which.
func pickSession() (string, error) {
	type row struct{ sess, name, agent string }
	var rows []row
	for _, s := range sessionNames() {
		pid, proto, _ := sessionDaemon(s)
		if !alive(pid) || proto < 3 {
			continue
		}
		var info struct{ Pid int }
		if b, err := os.ReadFile(filepath.Join(sessionDir(s), "info.json")); err == nil {
			json.Unmarshal(b, &info)
		}
		rows = append(rows, row{s, titleFor(s, sessionLabel(s)), scanTree(info.Pid).Agent})
	}
	if len(rows) == 0 {
		return "", errors.New("no sessions here that can be viewed (old daemons need `upgrade --shim`)")
	}
	sort.Slice(rows, func(i, j int) bool { return rows[i].name < rows[j].name })
	if len(rows) == 1 {
		return rows[0].sess, nil
	}
	for i, r := range rows {
		fmt.Printf("%2d  %-40s %-8s %s\n", i+1, r.name, r.agent, r.sess)
	}
	fmt.Print("view which? ")
	line, _ := bufio.NewReader(os.Stdin).ReadString('\n')
	n, err := strconv.Atoi(strings.TrimSpace(line))
	if err != nil || n < 1 || n > len(rows) {
		return "", errors.New("no such session")
	}
	return rows[n-1].sess, nil
}
