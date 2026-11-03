package main

// In-place daemon upgrades. On SIGUSR2 the daemon re-execs the (rebuilt)
// binary at its own path, keeping its pid, so the session's program is still
// its child and never notices. The pty and the listening socket cross the
// exec as inherited fds; the output ring, the offsets and the rest go
// through a handoff file in the session dir. Clients lose their connection
// and reconnect at the exact byte they reached (the listening socket queues
// them meanwhile), so nothing is lost or repeated.
//
// `cove-remote upgrade HOST` (and install-linux.sh) signal every daemon on
// the host that speaks protoVersion 3 or later. Older daemons don't know
// SIGUSR2 (it would kill them) and are skipped; shim.go can front them.

import (
	"encoding/json"
	"errors"
	"fmt"
	"log"
	"net"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
)

// handoffVersion is what `cove-remote version` reports: the state format a
// binary can resume from.
const handoffVersion = 1

type handoffState struct {
	Version   int              `json:"version"`
	H         hello            `json:"hello"`
	Created   int64            `json:"created"`
	Start     int64            `json:"start"`
	Head      int64            `json:"head"`
	InRecv    map[string]int64 `json:"in_recv"`
	Attaches  int              `json:"attaches"`
	SizeOwner string           `json:"size_owner"`
	Cols      int              `json:"cols"`
	Rows      int              `json:"rows"`
	Exited    bool             `json:"exited"`
	ExitCode  int              `json:"exit_code"`
	Delivered bool             `json:"delivered"`
	Meta      json.RawMessage  `json:"meta,omitempty"`
	Label     json.RawMessage  `json:"label,omitempty"`
	Pid       int              `json:"pid"`
	PtmxFd    int              `json:"ptmx_fd"` // -1 for a shim
	LnFd      int              `json:"ln_fd"`
	Up        *upstreamState   `json:"up,omitempty"`
}

func runVersion() {
	fmt.Printf("cove-remote proto %d handoff %d\n", protoVersion, handoffVersion)
}

// preflight runs the binary we're about to exec, so a broken or old build
// never replaces a working daemon (there's no way back after the exec).
func preflight(exe string) error {
	out, err := exec.Command(exe, "version").Output()
	if err != nil {
		return fmt.Errorf("%s version: %v", exe, err)
	}
	var proto, ho int
	if _, err := fmt.Sscanf(strings.TrimSpace(string(out)), "cove-remote proto %d handoff %d", &proto, &ho); err != nil || ho < 1 {
		return fmt.Errorf("%s can't take a handoff (%q)", exe, strings.TrimSpace(string(out)))
	}
	return nil
}

func inheritFd(sc syscall.Conn) (int, error) {
	rc, err := sc.SyscallConn()
	if err != nil {
		return -1, err
	}
	fd := -1
	var ferr error
	err = rc.Control(func(u uintptr) {
		fd = int(u)
		_, ferr = unix.FcntlInt(u, unix.F_SETFD, 0)
	})
	if err == nil {
		err = ferr
	}
	return fd, err
}

func closeOnExec(fd int) {
	if fd >= 0 {
		unix.FcntlInt(uintptr(fd), unix.F_SETFD, unix.FD_CLOEXEC)
	}
}

func (d *daemon) upgrade() error {
	exe, err := os.Executable()
	if err != nil {
		return err
	}
	if err := preflight(exe); err != nil {
		return err
	}
	log.Printf("upgrading in place to %s", exe)
	d.mu.Lock()
	d.upgrading = true
	d.mu.Unlock()
	// Stop the output source where it stands.
	readerParked := false
	if d.up != nil {
		d.up.pause()
	} else if !d.isExited() {
		d.ptmx.SetReadDeadline(time.Now())
		select {
		case <-d.parked:
			readerParked = true
		case <-time.After(500 * time.Millisecond):
			// No deadline support: the reader is blocked in read() holding
			// nothing, and the unread bytes stay in the pty.
		}
	}
	abort := func(err error) error {
		d.upgrading = false
		d.mu.Unlock()
		if readerParked {
			d.resume <- struct{}{}
		}
		if d.up != nil {
			d.up.unpause()
		}
		return err
	}
	d.mu.Lock() // held until the exec: nothing moves
	st := handoffState{Version: handoffVersion, H: d.h, Created: d.created, Start: d.start, Head: d.head,
		InRecv: d.inRecv, Attaches: d.attaches, SizeOwner: d.sizeOwner, Cols: d.cols, Rows: d.rows,
		Exited: d.exited, ExitCode: d.exitCode, Delivered: d.delivered, Meta: d.meta, Label: d.label,
		Pid: d.pid, PtmxFd: -1}
	if d.up != nil {
		st.Up = d.up.state()
	}
	st.LnFd, err = inheritFd(d.ln)
	if err != nil {
		return abort(err)
	}
	if d.ptmx != nil {
		if st.PtmxFd, err = inheritFd(d.ptmx); err != nil {
			closeOnExec(st.LnFd)
			return abort(err)
		}
	}
	ringPath := filepath.Join(d.dir, "handoff.ring")
	statePath := filepath.Join(d.dir, "handoff.json")
	b, _ := json.Marshal(st)
	if err := os.WriteFile(ringPath, d.ring, 0o600); err == nil {
		err = os.WriteFile(statePath, b, 0o600)
	}
	if err == nil {
		err = syscall.Exec(exe, []string{exe, "serve", "--handoff", statePath}, os.Environ())
	}
	// Still here: the exec failed, and the old code carries on.
	closeOnExec(st.LnFd)
	closeOnExec(st.PtmxFd)
	os.Remove(statePath)
	os.Remove(ringPath)
	return abort(err)
}

func (d *daemon) isExited() bool {
	d.mu.Lock()
	defer d.mu.Unlock()
	return d.exited
}

func resumeHandoff(statePath string) error {
	b, err := os.ReadFile(statePath)
	if err != nil {
		return err
	}
	var st handoffState
	if err := json.Unmarshal(b, &st); err != nil {
		return err
	}
	if st.Version > handoffVersion {
		return fmt.Errorf("handoff version %d is newer than this binary", st.Version)
	}
	ringPath := filepath.Join(filepath.Dir(statePath), "handoff.ring")
	ring, err := os.ReadFile(ringPath)
	if err != nil {
		return err
	}
	os.Remove(statePath)
	os.Remove(ringPath)
	d := newDaemon(st.H)
	d.created, d.ring, d.start, d.head = st.Created, ring, st.Start, st.Head
	if st.InRecv != nil {
		d.inRecv = st.InRecv
	}
	for id := range d.inRecv {
		d.inSeen[id] = time.Now()
	}
	d.attaches, d.sizeOwner, d.cols, d.rows = st.Attaches, st.SizeOwner, st.Cols, st.Rows
	d.exited, d.exitCode, d.delivered = st.Exited, st.ExitCode, st.Delivered
	d.meta, d.label, d.pid = []byte(st.Meta), []byte(st.Label), st.Pid
	if len(d.meta) == 0 {
		d.meta = nil
	}
	if len(d.label) == 0 {
		d.label = nil
	}
	lf := os.NewFile(uintptr(st.LnFd), "listener")
	l, err := net.FileListener(lf)
	lf.Close()
	if err != nil {
		return fmt.Errorf("listener: %w", err)
	}
	ul, ok := l.(*net.UnixListener)
	if !ok {
		return errors.New("listener is not a unix socket")
	}
	ul.SetUnlinkOnClose(false)
	d.ln = ul
	if st.Up != nil {
		d.up = resumeUpstream(st.Up)
		d.outDir = filepath.Join(d.dir, "shim-out")
		d.writeShimInfo()
	} else {
		closeOnExec(st.PtmxFd)
		d.ptmx = os.NewFile(uintptr(st.PtmxFd), "ptmx")
		if d.proc, err = os.FindProcess(d.pid); err != nil {
			return err
		}
		if d.exited {
			go func() {
				d.proc.Wait() // reap it if it hasn't been
			}()
		}
	}
	log.Printf("resumed after upgrade: pid %d, head %d, %d bytes of ring", d.pid, d.head, len(d.ring))
	if d.up == nil && d.exited {
		return d.runExited()
	}
	return d.run()
}

// runExited serves a session whose program ended before the upgrade, until
// a client has seen the exit.
func (d *daemon) runExited() error {
	go d.pumpCoveDir()
	go d.acceptLoop()
	go d.signals()
	d.writeStatus()
	for {
		time.Sleep(time.Second)
		d.mu.Lock()
		done := d.delivered || (len(d.clients) == 0 && time.Since(d.lastDetach) > time.Hour)
		d.mu.Unlock()
		if done {
			time.Sleep(500 * time.Millisecond)
			d.ln.Close()
			os.RemoveAll(d.dir)
			return nil
		}
	}
}

// --- triggering it -------------------------------------------------------------

// sessionDaemon says which process serves a session's socket and whether it
// speaks protoVersion 3 (several clients, upgrades): a live shim in front of
// an old daemon, else the daemon from info.json.
func sessionDaemon(sess string) (pid int, proto int, shim bool) {
	dir := sessionDir(sess)
	var s struct{ Daemon, Proto int }
	if b, err := os.ReadFile(filepath.Join(dir, "shim.json")); err == nil && json.Unmarshal(b, &s) == nil && alive(s.Daemon) {
		return s.Daemon, s.Proto, true
	}
	s.Proto = 0
	if b, err := os.ReadFile(filepath.Join(dir, "info.json")); err == nil {
		json.Unmarshal(b, &s)
	}
	return s.Daemon, s.Proto, false
}

func alive(pid int) bool {
	return pid > 0 && syscall.Kill(pid, 0) == nil
}

func sessionNames() []string {
	ps, _ := filepath.Glob(filepath.Join(baseDir(), "*", "info.json"))
	var out []string
	for _, p := range ps {
		out = append(out, filepath.Base(filepath.Dir(p)))
	}
	return out
}

// localUpgrade signals the daemons on this host to re-exec themselves, and
// fronts the named old ones with a shim.
func localUpgrade(args []string) error {
	var shims []string
	for i := 0; i < len(args); i++ {
		if args[i] == "--shim" && i+1 < len(args) {
			shims = append(shims, args[i+1])
			i++
		}
	}
	exe, _ := os.Executable()
	if err := preflight(exe); err != nil {
		return err
	}
	for _, s := range shims {
		if err := startShim(s); err != nil {
			fmt.Printf("%-22s shim failed: %v\n", s, err)
		} else {
			fmt.Printf("%-22s fronted by a shim (viewable, upgradable; the old daemon runs on)\n", s)
		}
	}
	for _, s := range sessionNames() {
		pid, proto, shim := sessionDaemon(s)
		if !alive(pid) {
			continue
		}
		if proto < 3 {
			fmt.Printf("%-22s old daemon (pid %d), left alone: `upgrade HOST --shim %s` fronts it\n", s, pid, s)
			continue
		}
		if contains(shims, s) {
			continue
		}
		before := statusStamp(s)
		if err := syscall.Kill(pid, syscall.SIGUSR2); err != nil {
			fmt.Printf("%-22s signal failed: %v\n", s, err)
			continue
		}
		ok := false
		for t := 0; t < 50 && !ok; t++ {
			time.Sleep(100 * time.Millisecond)
			ok = statusStamp(s) != before && procExe(pid) == exe
		}
		what := "daemon"
		if shim {
			what = "shim"
		}
		if ok {
			fmt.Printf("%-22s %s %d upgraded in place\n", s, what, pid)
		} else {
			fmt.Printf("%-22s %s %d did not confirm the upgrade (see its log)\n", s, what, pid)
		}
	}
	return nil
}

func contains(xs []string, s string) bool {
	for _, x := range xs {
		if x == s {
			return true
		}
	}
	return false
}

func statusStamp(s string) string {
	st, err := os.Stat(filepath.Join(sessionDir(s), "status.json"))
	if err != nil {
		return ""
	}
	return st.ModTime().String()
}
