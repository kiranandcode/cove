package main

// `cove-remote start`: run a program in a new session on this host with no
// client attached (the devbox's autopilot uses it). It starts the same daemon
// `bridge` starts, so `ls` lists it, `attach --session NAME HOST` from the Mac
// reattaches with the full replay, and the host's idle check sees it.

import (
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"io"
	"net"
	"os"
	"path/filepath"
	"strings"
	"time"
)

func runStart(args []string) error {
	fs := flag.NewFlagSet("start", flag.ExitOnError)
	session := fs.String("session", "", "session name (required)")
	name := fs.String("name", "", "the termling name `ls` and the Mac show")
	cwd := fs.String("cwd", "", "working directory (default: here)")
	cols := fs.Int("cols", 0, "pty columns until a client attaches (default 110)")
	rows := fs.Int("rows", 0, "pty rows until a client attaches (default 32)")
	fs.Usage = func() {
		fmt.Fprintln(os.Stderr, "usage: cove-remote start --session NAME [--name TITLE] [--cwd DIR] [-- command...]")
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
	if fs.NArg() != 0 || *session == "" {
		fs.Usage()
		os.Exit(2)
	}
	h, err := startHello(*session, *name, *cwd, *cols, *rows, cmdArgs)
	if err != nil {
		return err
	}
	if c, err := net.Dial("unix", filepath.Join(sessionDir(h.Session), "sock")); err == nil {
		c.Close()
		return fmt.Errorf("session %s is already running", h.Session)
	}
	// dialOrStart starts the daemon detached (its own session, output to the
	// session log) and returns once its socket answers. Hanging up without a
	// hello leaves the daemon as if nobody had connected.
	c, err := dialOrStart(h)
	if err != nil {
		return err
	}
	defer c.Close()
	// A successful dial can still be queued in the kernel while serve
	// starts the pty. Wait for serve to accept and close our empty probe.
	c.SetReadDeadline(time.Now().Add(8 * time.Second))
	if err := c.(*net.UnixConn).CloseWrite(); err != nil {
		return err
	}
	if _, err := io.Copy(io.Discard, c); err != nil {
		return fmt.Errorf("waiting for session %s: %w", h.Session, err)
	}
	if _, err := os.Stat(filepath.Join(sessionDir(h.Session), "info.json")); err != nil {
		return errors.New("session daemon started but wrote no info.json (see " + sessionDir(h.Session) + "/log)")
	}
	fmt.Println(h.Session)
	return nil
}

// startHello is the hello a detached session is created from: what attach
// would send, minus the terminal it doesn't have.
func startHello(sess, name, cwd string, cols, rows int, cmdArgs []string) (hello, error) {
	if !sessionRe.MatchString(sess) {
		return hello{}, fmt.Errorf("bad session name %q", sess)
	}
	if cwd == "" {
		cwd, _ = os.Getwd()
	}
	if abs, err := filepath.Abs(cwd); err == nil {
		cwd = abs
	}
	if st, err := os.Stat(cwd); err != nil || !st.IsDir() {
		return hello{}, fmt.Errorf("no directory %s", cwd)
	}
	var cmd string
	if len(cmdArgs) == 1 {
		cmd = cmdArgs[0] // one word may be a whole shell line, as for attach
	} else {
		q := make([]string, len(cmdArgs))
		for i, a := range cmdArgs {
			q[i] = shellQuote(a)
		}
		cmd = strings.Join(q, " ")
	}
	// The Mac's kitty will show it: give the program kitty's TERM (childEnv
	// falls back to xterm-256color without the terminfo) and the Cove
	// integration a local termling would get. Started sessions are unattended
	// agents, so the failure-modes Stop hook (which records Kiran's
	// corrections) stays off in them.
	env := map[string]string{"TERM": "xterm-kitty", "COLORTERM": "truecolor", "COVE": "1", "COVE_SESSION": sess,
		"FAILURE_MODES_OFF": "1"}
	for _, k := range []string{"LANG", "LC_ALL", "LC_CTYPE"} {
		if v := os.Getenv(k); v != "" {
			env[k] = v
		}
	}
	return hello{Session: sess, Client: fmt.Sprintf("start-%d", os.Getpid()), Resume: -1,
		Cols: cols, Rows: rows, Cwd: cwd, Cmd: cmd, Env: env, Name: name}, nil
}

// startLabel is the label a started session carries until the Mac attaches
// and sends its own: the name, and no Mac termling open.
func startLabel(name string) []byte {
	b, _ := json.Marshal(label{Name: name, Closed: true})
	return b
}
