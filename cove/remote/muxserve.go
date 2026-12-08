package main

// `cove-remote mux`: the host's end of a link (link.go). ssh runs it once per
// link, and each channel the link opens is either a bridge (exactly what
// `bridge` does for its own ssh: the attach protocol to a session daemon) or
// one of the host-side commands the Mac runs (ls, kill, upgrade, send), its
// stdout carried back and its exit status in the close.

import (
	"bufio"
	"bytes"
	"errors"
	"io"
	"os"
	"os/exec"
	"time"

	"golang.org/x/term"
)

// muxCommands are what an exec channel may run: `cove-remote local-NAME`.
var muxCommands = map[string]bool{"ls": true, "kill": true, "upgrade": true, "send": true}

// muxIdle: the link pings every few seconds, so a mux that hears nothing for
// this long has lost it (its ssh may take far longer to notice) and goes,
// taking its bridges with it.
const muxIdle = 60 * time.Second

func runMux() error {
	if term.IsTerminal(0) {
		if _, err := term.MakeRaw(0); err != nil { // as runBridge: a clean 8-bit pipe
			return err
		}
	}
	os.Stdout.WriteString(muxReadyMarker)
	m := newMuxConn(bufio.NewReaderSize(os.Stdin, 256<<10), os.Stdout)
	m.onOpen = func(ch *muxChan, o muxOpen) {
		switch o.Kind {
		case "bridge":
			err := serveBridge(bufio.NewReaderSize(ch, 64<<10), ch)
			c := muxClosed{}
			if err != nil {
				c.Code, c.Err = 1, err.Error()
			}
			ch.closeWith(c)
		case "exec":
			ch.closeWith(muxExec(ch, o))
		default:
			ch.closeWith(muxClosed{Code: -1, Err: "unknown channel kind " + o.Kind})
		}
	}
	go func() {
		for range time.Tick(5 * time.Second) {
			if time.Since(time.Unix(0, m.lastRecv.Load())) > muxIdle {
				os.Exit(0)
			}
		}
	}()
	err := m.run()
	if errors.Is(err, io.EOF) {
		return nil
	}
	return err
}

func muxExec(ch *muxChan, o muxOpen) muxClosed {
	if !muxCommands[o.Cmd] {
		return muxClosed{Code: 2, Err: "can't run " + o.Cmd + " over the link"}
	}
	self, err := os.Executable()
	if err != nil {
		return muxClosed{Code: 1, Err: err.Error()}
	}
	cmd := exec.Command(self, append([]string{"local-" + o.Cmd}, o.Args...)...)
	var stderr bytes.Buffer
	cmd.Stdout, cmd.Stderr = ch, &stderr
	err = cmd.Run()
	c := muxClosed{Stderr: stderr.String()}
	var ee *exec.ExitError
	if errors.As(err, &ee) {
		c.Code = ee.ExitCode()
	} else if err != nil {
		c.Code, c.Err = 1, err.Error()
	}
	return c
}
