package main

// Keeping attach out of the shell's job control. A termling types `cove-remote
// attach ...` at its shell, so attach used to be a plain foreground job: stop
// it (SIGSTOP, as pausing a storm of reconnects did) and the shell took the
// terminal back, printed "suspended" and its prompt, and the attach, even
// once continued, was a background job that couldn't read its terminal. That
// detached 31 windows at once.
//
// Now attach, started as a job, runs the real client in a process group of
// its own that it makes the terminal's foreground, and becomes `cove-remote
// hold`: a waiter that ignores job-control signals, forwards the hangup when
// the termling closes, and exits with the client's status. The shell only ever
// sees the holder, which nothing stops, so stopping or continuing the client
// (still `cove-remote attach ...`, as before) never reaches the shell: it just
// freezes and then carries on in the same window. Pausing a host is better
// done with `cove-remote link-ctl HOST pause` anyway.

import (
	"os"
	"os/exec"
	"os/signal"
	"strconv"
	"syscall"
	"time"

	"golang.org/x/sys/unix"
	"golang.org/x/term"
)

const workerEnv = "COVE_REMOTE_WORKER" // set in the client: the holder's pid

// leaveJobControl returns in the process that should be the client: the
// worker it starts, or this one when there is no job control to leave (not a
// terminal, already the worker, or exec'd as the session leader).
func leaveJobControl() {
	if os.Getenv(workerEnv) != "" || !term.IsTerminal(0) {
		return
	}
	pgrp := syscall.Getpgrp()
	sid, err := unix.Getsid(0)
	if err != nil || sid == pgrp {
		return // the session leader: no shell above us to take the terminal
	}
	// A job-control shell gives a new job the terminal from its own side of
	// the fork, so it may not have yet: allow it a moment. Some never do
	// (the shell's group keeps it); that's still the shell's foreground job.
	for i := 0; ; i++ {
		fg, err := unix.IoctlGetInt(0, unix.TIOCGPGRP)
		if err != nil {
			return
		}
		if fg == pgrp {
			break
		}
		if i == 30 {
			if fg != sid {
				return // some other group has it: we're not its foreground job
			}
			break
		}
		time.Sleep(10 * time.Millisecond)
	}
	self, err := os.Executable()
	if err != nil {
		return
	}
	cmd := exec.Command(self, os.Args[1:]...)
	cmd.Env = append(os.Environ(), workerEnv+"="+strconv.Itoa(os.Getpid()))
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	cmd.SysProcAttr = &syscall.SysProcAttr{Setpgid: true, Foreground: true, Ctty: 0}
	if err := cmd.Start(); err != nil {
		return // run as a plain job, as before
	}
	pid := cmd.Process.Pid
	// Become the holder under a name of its own, so nothing that looks for
	// attach processes (by pid or `pgrep -f "cove-remote attach"`) finds it.
	syscall.Exec(self, []string{"cove-remote", "hold", strconv.Itoa(pid)}, os.Environ())
	hold(pid) // the exec failed: hold from here
}

func runHold(args []string) error {
	if len(args) != 1 {
		usage()
	}
	pid, err := strconv.Atoi(args[0])
	if err != nil {
		usage()
	}
	hold(pid)
	return nil
}

func hold(pid int) {
	signal.Ignore(syscall.SIGTSTP, syscall.SIGTTIN, syscall.SIGTTOU, syscall.SIGINT, syscall.SIGQUIT,
		syscall.SIGUSR2, syscall.SIGWINCH, syscall.SIGPIPE)
	sigs := make(chan os.Signal, 4)
	signal.Notify(sigs, syscall.SIGHUP, syscall.SIGTERM)
	go func() {
		for s := range sigs {
			syscall.Kill(pid, s.(syscall.Signal)) // the termling closed: the client detaches
		}
	}()
	for {
		var ws syscall.WaitStatus
		_, err := syscall.Wait4(pid, &ws, 0, nil)
		if err == syscall.EINTR {
			continue
		}
		if err != nil {
			os.Exit(1)
		}
		switch {
		case ws.Exited():
			os.Exit(ws.ExitStatus())
		case ws.Signaled():
			os.Exit(128 + int(ws.Signal()))
		}
	}
}

// holderGone says whether this client's holder has died (killed outright):
// the shell has the terminal back, so the client should detach.
func holderGone() bool {
	h, err := strconv.Atoi(os.Getenv(workerEnv))
	return err == nil && h > 0 && os.Getppid() != h
}
