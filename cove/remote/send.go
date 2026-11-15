package main

// `cove-remote local-send SESSION TEXT`: type TEXT and then Enter into a
// session on this host, as if someone had typed it in its terminal. The agent
// census (cove/census/agent-census.py) uses it to wake an agent that stopped on
// a usage limit. It connects to the daemon's socket as a viewer (so it never
// takes the pty's size or the board's place), sends TEXT, waits for the ack,
// pauses so a TUI (Claude Code) takes the text as typed rather than as a paste
// ending in Enter, then sends a lone "\r".

import (
	"bufio"
	"encoding/json"
	"errors"
	"flag"
	"fmt"
	"net"
	"os"
	"path/filepath"
	"time"
)

func runLocalSend(args []string) error {
	fs := flag.NewFlagSet("local-send", flag.ExitOnError)
	pause := fs.Duration("pause", 600*time.Millisecond, "wait between the text and Enter")
	noEnter := fs.Bool("no-enter", false, "type the text only")
	fs.Usage = func() {
		fmt.Fprintln(os.Stderr, "usage: cove-remote local-send [--pause 600ms] [--no-enter] SESSION TEXT")
		fs.PrintDefaults()
	}
	fs.Parse(args)
	if fs.NArg() != 2 {
		fs.Usage()
		os.Exit(2)
	}
	sess, text := fs.Arg(0), fs.Arg(1)
	if !sessionRe.MatchString(sess) {
		return fmt.Errorf("bad session name %q", sess)
	}
	if _, err := os.Stat(filepath.Join(sessionDir(sess), "info.json")); err != nil {
		return fmt.Errorf("no session %s", sess)
	}
	if _, proto, _ := sessionDaemon(sess); proto < 3 {
		// An old daemon serves one client at a time: connecting would kick the Mac off.
		return fmt.Errorf("session %s has an old daemon; `cove-remote local-upgrade --shim %s` fronts it", sess, sess)
	}
	enter := ""
	if !*noEnter {
		enter = "\r"
	}
	return sendInput(sess, text, enter, *pause)
}

// sendInput writes text, then (after pause) enter, into sess's pty, each
// acknowledged by the daemon before it returns.
func sendInput(sess, text, enter string, pause time.Duration) error {
	c, err := net.DialTimeout("unix", filepath.Join(sessionDir(sess), "sock"), 5*time.Second)
	if err != nil {
		return fmt.Errorf("session %s isn't answering: %v", sess, err)
	}
	defer c.Close()
	c.SetDeadline(time.Now().Add(15*time.Second + pause))
	fw := &frameWriter{w: c}
	host, _ := os.Hostname()
	// A fresh client id each time: input offsets are per client, from 0.
	h := hello{Session: sess, Client: fmt.Sprintf("send-%s-%d-%d", host, os.Getpid(), time.Now().UnixNano()),
		Resume: -1, Replay: 1, Viewer: true}
	if err := fw.json(fHello, h); err != nil {
		return err
	}
	r := bufio.NewReaderSize(c, 64<<10)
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
	if w.Exited {
		return fmt.Errorf("session %s's program has exited", sess)
	}
	// Output and the rest arrive regardless; only acks matter here.
	acks := make(chan int64, 8)
	go func() {
		for {
			f, err := readFrame(r)
			if err != nil {
				close(acks)
				return
			}
			if f.t == fInputAck {
				ack, _ := u64(f.p)
				acks <- ack
			}
		}
	}()
	waitAck := func(want int64) error {
		for {
			select {
			case a, ok := <-acks:
				if !ok {
					return errors.New("the daemon hung up")
				}
				if a >= want {
					return nil
				}
			case <-time.After(5 * time.Second):
				return errors.New("no ack from the daemon")
			}
		}
	}
	var off int64
	if text != "" {
		if err := fw.offset(fInput, off, []byte(text)); err != nil {
			return err
		}
		off += int64(len(text))
		if err := waitAck(off); err != nil {
			return err
		}
	}
	if enter != "" {
		if text != "" {
			time.Sleep(pause)
		}
		if err := fw.offset(fInput, off, []byte(enter)); err != nil {
			return err
		}
		off += int64(len(enter))
		if err := waitAck(off); err != nil {
			return err
		}
	}
	return nil
}
