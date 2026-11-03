package main

// `cove-remote windows` runs in a niri (covewm) session on a host and gives
// each cove-remote session there a kitty window running `cove-remote view`,
// so a termling the Mac runs here shows up on this screen too. covewm makes
// every kitty window a termling, so it gets a nameplate (the viewer titles it
// `name @ mac`), crew and a place on the board like any other.
//
// The Mac's Cove stays the board of record. A window opens for every session
// whose daemon can be shared (protoVersion 3, or an old one behind a shim)
// and whose Mac termling hasn't been closed; it closes when the Mac termling
// closes (the label says so) or the session ends (the viewer exits). Closing
// the window here only hides it until the Mac termling is reopened. The
// Mac's attention state is mirrored onto the termling's status.
//
// It keeps no state that a restart loses: it finds its windows again by
// their `cove-remote view SESSION` processes.

import (
	"encoding/json"
	"flag"
	"fmt"
	"log"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

type winState struct {
	Dismissed map[string]bool `json:"dismissed"` // closed here; until the Mac closes and reopens it
}

func runWindows(args []string) error {
	fs := flag.NewFlagSet("windows", flag.ExitOnError)
	kitty := fs.String("kitty", "kitty", "the terminal to open views in")
	once := fs.Bool("once", false, "one pass, then exit (for testing)")
	fs.Parse(args)
	findSession()
	self, err := os.Executable()
	if err != nil {
		return err
	}
	statePath := filepath.Join(baseDir(), "windows.json")
	st := winState{Dismissed: map[string]bool{}}
	if b, err := os.ReadFile(statePath); err == nil {
		json.Unmarshal(b, &st)
		if st.Dismissed == nil {
			st.Dismissed = map[string]bool{}
		}
	}
	save := func() {
		b, _ := json.Marshal(st)
		writeAtomic(statePath, b)
	}
	opened := map[string]int{}      // session -> kitty pid, for the windows we know of
	status := map[string]string{}   // session -> the termling status we last set
	lastClosed := map[string]bool{} // the Mac termling's closed flag last pass
	named := map[string]string{}    // session -> the plate name we last set
	log.Printf("windows: watching %s", baseDir())
	for {
		views := viewWindows()
		want := map[string]bool{}
		names := sessionNames()
		for s := range st.Dismissed {
			if !contains(names, s) { // the session is over: forget it
				delete(st.Dismissed, s)
				save()
			}
		}
		for _, s := range names {
			pid, proto, _ := sessionDaemon(s)
			if !alive(pid) || proto < 3 || sessionExited(s) {
				continue
			}
			l := sessionLabel(s)
			if lastClosed[s] && !l.Closed && st.Dismissed[s] {
				delete(st.Dismissed, s) // the Mac reopened it: show it again
				save()
			}
			lastClosed[s] = l.Closed
			want[s] = !l.Closed && !st.Dismissed[s]
		}
		for s, kpid := range opened {
			if _, ok := views[s]; !ok {
				delete(opened, s)
				delete(status, s)
				delete(named, s)
				if want[s] {
					log.Printf("windows: %s (kitty %d) was closed here; hidden until the Mac reopens it", s, kpid)
					st.Dismissed[s] = true
					want[s] = false
					save()
				}
			}
		}
		for s, kpid := range views {
			opened[s] = kpid
			if !want[s] {
				if sessionLive(s) {
					log.Printf("windows: closing %s (closed on the Mac)", s)
					syscall.Kill(kpid, syscall.SIGTERM)
				}
			}
		}
		for s, w := range want {
			if !w {
				continue
			}
			if _, ok := views[s]; !ok {
				if kpid, err := openView(*kitty, self, s); err != nil {
					log.Printf("windows: open %s: %v", s, err)
				} else {
					log.Printf("windows: opened %s (kitty %d)", s, kpid)
					opened[s] = kpid
				}
			}
		}
		syncTermlings(opened, status, named)
		if *once {
			return nil
		}
		time.Sleep(time.Second)
	}
}

// sessionLive says whether a session still runs (a window for a session
// that ended closes by itself when its viewer sees the exit).
func sessionLive(s string) bool {
	pid, _, _ := sessionDaemon(s)
	return alive(pid) && !sessionExited(s)
}

func sessionExited(s string) bool {
	var st struct{ Exited bool }
	if b, err := os.ReadFile(filepath.Join(sessionDir(s), "status.json")); err == nil {
		json.Unmarshal(b, &st)
	}
	return st.Exited
}

// viewWindows finds the kitty windows showing a session: the parents of
// `cove-remote view SESSION` processes.
func viewWindows() map[string]int {
	out := map[string]int{}
	kids, comm, ok := procTable()
	if !ok {
		return out
	}
	parent := map[int]int{}
	for p, cs := range kids {
		for _, c := range cs {
			parent[c] = p
		}
	}
	for pid := range comm {
		args, err := procArgs(pid)
		if err != nil || len(args) < 3 || args[1] != "view" || !strings.HasSuffix(filepath.Base(args[0]), "cove-remote") {
			continue
		}
		s := args[len(args)-1]
		if p := parent[pid]; p > 1 && sessionRe.MatchString(s) {
			out[s] = p
		}
	}
	return out
}

func openView(kitty, self, s string) (int, error) {
	var st struct{ Cols, Rows int }
	if b, err := os.ReadFile(filepath.Join(sessionDir(s), "status.json")); err == nil {
		json.Unmarshal(b, &st)
	}
	if st.Cols <= 0 || st.Rows <= 0 {
		st.Cols, st.Rows = 110, 32
	}
	cmd := exec.Command(kitty,
		"--class", "cove-remote",
		"-o", "remember_window_size=no",
		"-o", fmt.Sprintf("initial_window_width=%dc", st.Cols),
		"-o", fmt.Sprintf("initial_window_height=%dc", st.Rows),
		self, "view", s)
	cmd.Env = os.Environ()
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true}
	devnull, _ := os.OpenFile(os.DevNull, os.O_RDWR, 0)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = devnull, devnull, devnull
	if err := cmd.Start(); err != nil {
		return 0, err
	}
	go cmd.Wait() // reap it when the window closes
	return cmd.Process.Pid, nil
}

// syncTermlings gives each window's covewm termling the Mac's nameplate
// (covewm would show "cove-remote · title") and its attention: needs while
// the Mac Cove has it waiting for the user, else idle.
func syncTermlings(opened map[string]int, last, named map[string]string) {
	if len(opened) == 0 {
		return
	}
	out, err := exec.Command("niri", "msg", "-j", "windows").Output()
	if err != nil {
		return
	}
	var wins []struct {
		ID  int `json:"id"`
		Pid int `json:"pid"`
	}
	if json.Unmarshal(out, &wins) != nil {
		return
	}
	byPid := map[int]int{}
	for _, w := range wins {
		byPid[w.Pid] = w.ID
	}
	for s, kpid := range opened {
		id, ok := byPid[kpid]
		if !ok {
			continue
		}
		if name := titleFor(s, sessionLabel(s)); named[s] != name {
			if exec.Command("niri", "msg", "action", "termling", "name", name, "--id", strconv.Itoa(id)).Run() == nil {
				named[s] = name
			}
		}
		want := macStatus(s)
		if want == "" || last[s] == want {
			continue
		}
		if exec.Command("niri", "msg", "action", "termling", "status", want, "--id", strconv.Itoa(id)).Run() == nil {
			last[s] = want
		}
	}
}

func macStatus(s string) string {
	b, err := os.ReadFile(filepath.Join(sessionDir(s), "cove", "state.json"))
	if err != nil {
		return ""
	}
	var st struct {
		Terminals []struct {
			Session   string `json:"session"`
			Attention bool   `json:"attention"`
		} `json:"terminals"`
	}
	if json.Unmarshal(b, &st) != nil {
		return ""
	}
	for _, t := range st.Terminals {
		if t.Session == s {
			if t.Attention {
				return "needs"
			}
			return "idle"
		}
	}
	return ""
}

// findSession fills in NIRI_SOCKET and WAYLAND_DISPLAY when started outside
// the session (ssh, a unit without the session's environment).
func findSession() {
	run := os.Getenv("XDG_RUNTIME_DIR")
	if run == "" {
		run = fmt.Sprintf("/run/user/%d", os.Getuid())
		os.Setenv("XDG_RUNTIME_DIR", run)
	}
	if os.Getenv("NIRI_SOCKET") == "" {
		if socks, _ := filepath.Glob(filepath.Join(run, "niri.*.sock")); len(socks) > 0 {
			os.Setenv("NIRI_SOCKET", socks[len(socks)-1])
		}
	}
	if os.Getenv("WAYLAND_DISPLAY") == "" {
		// niri.wayland-1.2283.sock -> wayland-1
		if f := filepath.Base(os.Getenv("NIRI_SOCKET")); strings.HasPrefix(f, "niri.") {
			if parts := strings.Split(f, "."); len(parts) >= 2 {
				os.Setenv("WAYLAND_DISPLAY", parts[1])
			}
		}
	}
}
