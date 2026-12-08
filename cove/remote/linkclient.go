package main

// Talking to a host's link (link.go) from attach, ls, kill, upgrade and send.

import (
	"bufio"
	"encoding/json"
	"errors"
	"fmt"
	"io"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"syscall"
	"time"
)

var errLegacy = errors.New("the host's cove-remote predates the link")

// dialLink connects to host's link, starting one if there is none.
func dialLink(host, remoteBin string) (net.Conn, error) {
	id := linkID(host, remoteBin)
	sock := linkSock(id)
	if c, err := net.Dial("unix", sock); err == nil {
		return c, nil
	}
	if err := spawnLink(host, remoteBin); err != nil {
		return nil, err
	}
	var err error
	for i := 0; i < 100; i++ {
		var c net.Conn
		if c, err = net.Dial("unix", sock); err == nil {
			return c, nil
		}
		time.Sleep(50 * time.Millisecond)
	}
	return nil, fmt.Errorf("the link to %s didn't start (see %s): %v", host,
		filepath.Join(linkDir(), id+".log"), err)
}

// spawnLink starts `cove-remote link HOST` in its own session, so it outlives
// whoever started it and no terminal's signals reach it. Several clients may
// race to start it; the link's lock keeps one.
func spawnLink(host, remoteBin string) error {
	self, err := os.Executable()
	if err != nil {
		return err
	}
	os.MkdirAll(linkDir(), 0o700)
	cmd := exec.Command(self, "link", "--remote-bin", remoteBin, host)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	cmd.Dir = "/"
	if err := cmd.Start(); err != nil {
		return err
	}
	go cmd.Wait()
	return nil
}

// linkRequest sends req on a fresh connection to the link and returns it with
// a reader for what comes back.
func linkRequest(host, remoteBin string, req linkReq) (net.Conn, *bufio.Reader, error) {
	c, err := dialLink(host, remoteBin)
	if err != nil {
		return nil, nil, err
	}
	req.Pid = os.Getpid()
	b, _ := json.Marshal(req)
	if _, err := c.Write(append(b, '\n')); err != nil {
		c.Close()
		return nil, nil, err
	}
	return c, bufio.NewReaderSize(c, 256<<10), nil
}

func readStatus(r *bufio.Reader) (linkStatus, error) {
	var st linkStatus
	line, err := r.ReadBytes('\n')
	if err != nil {
		return st, err
	}
	return st, json.Unmarshal(line, &st)
}

// linkExec runs `cove-remote local-CMD ARGS` on host over its link, its
// output to stdout and its errors to stderr, and returns its exit status.
// errLegacy means the host can't (the caller falls back to plain ssh); 255
// is ssh's own status for a host it can't reach, as callers expect.
func linkExec(host, cmd string, args []string, stdout, stderr io.Writer, wake bool) (int, error) {
	c, r, err := linkRequest(host, remoteBinEnv(host), linkReq{Kind: "exec", Cmd: cmd, Args: args, Wake: wake})
	if err != nil {
		return 1, err
	}
	defer c.Close()
	told := false
	for {
		st, err := readStatus(r)
		if err != nil {
			return 255, fmt.Errorf("the link to %s closed", host)
		}
		switch st.State {
		case "open":
		case "legacy":
			return 0, errLegacy
		case "failed", "paused":
			return 255, unreachableError{host, errors.New(st.State + " " + st.Detail)}
		case "waking":
			if !told {
				fmt.Fprintf(stderr, "cove-remote: waking %s\n", host)
				told = true
			}
			continue
		default:
			continue
		}
		break
	}
	for {
		f, err := readFrame(r)
		if err != nil {
			return 255, fmt.Errorf("the link to %s dropped", host)
		}
		switch f.t {
		case eOut:
			stdout.Write(f.p)
		case eExit:
			var e muxClosed
			json.Unmarshal(f.p, &e)
			io.WriteString(stderr, e.Stderr)
			if e.Err != "" {
				fmt.Fprintln(stderr, "cove-remote:", e.Err)
			}
			if e.Code < 0 {
				return 255, nil
			}
			return e.Code, nil
		}
	}
}

// runRemoteCmd is ls / kill / upgrade / send HOST ...: over the link, or for
// a host whose cove-remote predates it, over its own ssh as before.
func runRemoteCmd(cmd, host string, args []string) error {
	code, err := linkExec(host, cmd, args, os.Stdout, os.Stderr, true)
	if errors.Is(err, errLegacy) {
		err = runRemoteCmdSSH(cmd, host, args)
		if err == nil && cmd == "upgrade" {
			// The host may have just got a cove-remote that serves links: have
			// the link look again, so sessions move onto it as they reconnect.
			if c, r, err := linkRequest(host, remoteBinEnv(host), linkReq{Kind: "ctl", Cmd: "reconnect"}); err == nil {
				r.ReadBytes('\n')
				c.Close()
			}
		}
		return err
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "cove-remote:", err)
	}
	if code != 0 {
		os.Exit(code)
	}
	return nil
}

func runRemoteCmdSSH(cmd, host string, args []string) error {
	self := remoteBinFor(host)
	rest := ""
	for _, a := range args {
		rest += " " + shellQuote(a)
	}
	run := func() error {
		slot := handshakeSlot(host, nil)
		c := exec.Command("ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=8", "-o", "AddressFamily=inet", host,
			shellQuote(self)+" local-"+cmd+rest)
		c.Stdout, c.Stderr = os.Stdout, os.Stderr
		// The slot covers the whole of a short command: it's one handshake.
		defer func() {
			if slot != nil {
				slot.Close()
			}
		}()
		return c.Run()
	}
	err := run()
	if sshFailed(err) && wakeCommand(host) != "" {
		fmt.Fprintf(os.Stderr, "cove-remote: waking %s\n", host)
		if err = runWake(host, os.Stderr); err == nil {
			err = run()
		}
	}
	return err
}

// runLinkCtl: cove-remote link-ctl HOST status|reconnect|pause|resume.
// pause drops the host's link and keeps it down (its sessions wait, shown as
// reconnecting) until resume: the way to hold a host off, rather than
// stopping attach processes.
func runLinkCtl(args []string) error {
	if len(args) != 2 {
		return errors.New("usage: cove-remote link-ctl HOST status|reconnect|pause|resume")
	}
	host, what := args[0], args[1]
	req := linkReq{Kind: "ctl", Cmd: what}
	switch what {
	case "status":
		req = linkReq{Kind: "status"}
	case "reconnect", "pause", "resume":
	default:
		return errors.New("usage: cove-remote link-ctl HOST status|reconnect|pause|resume")
	}
	if what == "status" {
		if c, err := net.Dial("unix", linkSock(linkID(host, remoteBinEnv(host)))); err != nil {
			fmt.Println(`{"state":"none"}`) // no link: nothing to start one for
			return nil
		} else {
			c.Close()
		}
	}
	c, r, err := linkRequest(host, remoteBinEnv(host), req)
	if err != nil {
		return err
	}
	defer c.Close()
	line, err := r.ReadBytes('\n')
	if err != nil {
		return err
	}
	os.Stdout.Write(line)
	return nil
}

// remoteBinEnv is attach's default remote path ($COVE_REMOTE_BIN, else the
// host's), so commands find the same link as the host's attaches.
func remoteBinEnv(host string) string {
	if b := os.Getenv("COVE_REMOTE_BIN"); b != "" {
		return b
	}
	return remoteBinFor(host)
}
