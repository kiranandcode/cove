// cove-remote: live terminals on another machine (a Mac or Linux) that feel local.
//
//	cove-remote attach HOST [-- command]   run in a termling (local)
//	cove-remote start --session S -- cmd   on the host: a session with no client yet
//	cove-remote ls HOST                    list the sessions on HOST
//	cove-remote kill HOST SESSION          end a session on HOST
//	cove-remote upgrade HOST [--shim S]    re-exec HOST's daemons in place (new binary)
//	cove-remote send HOST SESSION TEXT     type TEXT + Enter into a session on HOST
//	cove-remote link-ctl HOST status|reconnect|pause|resume   the host's link (link.go)
//	cove-remote view [SESSION]             on the host: show a session here too
//	cove-remote local-send SESSION TEXT    on the host: type TEXT + Enter into a session
//	cove-remote windows                    on a niri host: a kitty window per session
//	cove-remote link HOST                  the one ssh connection to HOST (started for you)
//	cove-remote mux | bridge | serve       the remote halves (ssh runs the first two)
//
// See cove/skills/cove-remote/SKILL.md.
package main

import (
	"encoding/json"
	"fmt"
	"os"
	"path/filepath"
	"strings"
	"syscall"
)

func main() {
	if len(os.Args) < 2 {
		usage()
	}
	var err error
	switch os.Args[1] {
	case "supervise-ssh":
		err = superviseSSH(os.Args[2:])
	case "attach":
		err = runAttach(os.Args[2:])
	case "bridge":
		err = runBridge()
	case "start":
		err = runStart(os.Args[2:])
	case "serve":
		if len(os.Args) < 3 {
			usage()
		}
		err = runServe(os.Args[2:])
	case "version":
		runVersion()
	case "view":
		err = runView(os.Args[2:])
	case "windows":
		err = runWindows(os.Args[2:])
	case "local-upgrade":
		err = localUpgrade(os.Args[2:])
	case "ls", "kill", "upgrade", "send":
		if len(os.Args) < 3 {
			usage()
		}
		err = runRemoteCmd(os.Args[1], os.Args[2], os.Args[3:])
	case "link":
		err = runLink(os.Args[2:])
	case "link-ctl":
		err = runLinkCtl(os.Args[2:])
	case "mux":
		err = runMux()
	case "hold":
		err = runHold(os.Args[2:])
	case "local-ls":
		err = localLs()
	case "local-send":
		err = runLocalSend(os.Args[2:])
	case "local-kill":
		if len(os.Args) < 3 {
			usage()
		}
		err = localKill(os.Args[2])
	default:
		usage()
	}
	if err != nil {
		fmt.Fprintln(os.Stderr, "cove-remote:", err)
		os.Exit(1)
	}
}

func usage() {
	fmt.Fprintln(os.Stderr, `usage:
  cove-remote attach [--view] [flags] HOST [-- command...]
  cove-remote start --session NAME [--name TITLE] [--cwd DIR] [-- command...]   (on the host)
  cove-remote ls HOST
  cove-remote kill HOST SESSION
  cove-remote upgrade HOST [--shim SESSION]...
  cove-remote send HOST [--pause D] [--no-enter] SESSION TEXT
  cove-remote link-ctl HOST status|reconnect|pause|resume
  cove-remote view [--replay BYTES] [SESSION]      (on the host)
  cove-remote local-send [--pause D] SESSION TEXT  (on the host: TEXT, then Enter)
  cove-remote windows [--from LABEL]               (on a niri host)`)
	os.Exit(2)
}

func localLs() error {
	dirs, _ := filepath.Glob(filepath.Join(baseDir(), "*", "info.json"))
	for _, p := range dirs {
		var info struct {
			Session string `json:"session"`
			Cmd     string `json:"cmd"`
			Cwd     string `json:"cwd"`
			Pid     int    `json:"pid"`
			Daemon  int    `json:"daemon"`
		}
		b, err := os.ReadFile(p)
		if err != nil || json.Unmarshal(b, &info) != nil {
			continue
		}
		// Don't dial the socket: an old daemon would drop its client for us.
		state := "running"
		dpid, proto, shim := sessionDaemon(info.Session)
		if !alive(dpid) {
			state = "dead"
		} else if shim {
			state = "shimmed"
		} else if proto < 3 {
			state = "old"
		}
		m := scanTree(info.Pid)
		cwd := cwdOf(m.Pid)
		if cwd == "" {
			cwd = info.Cwd
		}
		name := sessionLabel(info.Session).Name
		if name == "" {
			name = "-"
		}
		// One line per session: an agent's prompt can span many.
		cmd := strings.Join(strings.Fields(info.Cmd), " ")
		fmt.Printf("%-22s %-8s %-8s %-24s %s  %s\n", info.Session, state, m.Agent, name, cwd, cmd)
	}
	return nil
}

func localKill(sess string) error {
	if !sessionRe.MatchString(sess) {
		return fmt.Errorf("bad session name %q", sess)
	}
	b, err := os.ReadFile(filepath.Join(sessionDir(sess), "info.json"))
	if err != nil {
		return fmt.Errorf("no session %s", sess)
	}
	var info struct{ Pid, Daemon int }
	json.Unmarshal(b, &info)
	syscall.Kill(-info.Pid, syscall.SIGHUP)
	syscall.Kill(info.Daemon, syscall.SIGTERM)
	os.RemoveAll(sessionDir(sess))
	return nil
}
