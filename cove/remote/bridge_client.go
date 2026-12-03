package main

import (
	"crypto/sha256"
	"errors"
	"fmt"
	"math/rand/v2"
	"os"
	"os/exec"
	"path/filepath"
	"strconv"
	"strings"
	"syscall"
	"time"
)

// The first failure costs 1–2s. Keep jitter at the ceiling, too.
type bridgeBackoff struct {
	base time.Duration
}

func (b *bridgeBackoff) next(uptime time.Duration) time.Duration {
	if b.base == 0 || uptime >= 30*time.Second {
		b.base = time.Second
	} else {
		b.base = min(2*b.base, 60*time.Second)
	}
	low := min(b.base, 45*time.Second)
	return low + rand.N(min(2*b.base, 60*time.Second)-low)
}

func bridgeLimit(host string) (int, error) {
	s := hostSetting(host, "max-bridges")
	if s == "" {
		return 8, nil
	}
	n, err := strconv.Atoi(s)
	if err != nil || n < 1 {
		return 0, fmt.Errorf("invalid max-bridges for %s: %q (want a positive integer)", host, s)
	}
	return n, nil
}

func lockBridgeFile(path string, flags int) (*os.File, error) {
	f, err := os.OpenFile(path, os.O_CREATE|os.O_RDWR, 0o600)
	if err != nil {
		return nil, err
	}
	for {
		err = syscall.Flock(int(f.Fd()), syscall.LOCK_EX|flags)
		if err != syscall.EINTR {
			break
		}
	}
	if err != nil {
		f.Close()
		return nil, err
	}
	return f, nil
}

// All routes for one logical host share the same locks. Keep the inodes:
// unlinking a held lock would let a second attach lock its replacement.
func (c *client) lockSession() error {
	dir := filepath.Join(os.Getenv("HOME"), ".cache", "cove-remote-attach",
		fmt.Sprintf("%x", sha256.Sum256([]byte(strings.ToLower(c.host)))))
	if err := os.MkdirAll(dir, 0o700); err != nil {
		return err
	}
	var err error
	c.sessionLock, err = lockBridgeFile(filepath.Join(dir, "session-"+c.h.Session), 0)
	return err
}

// waitBridgeSlot takes one of the host's max-bridges slots, waiting while all are
// held. The limit is re-read on every pass, so raising max-bridges frees waiting
// clients without a restart, and a wait is logged and shown once rather than silent.
func (c *client) waitBridgeSlot() (*os.File, error) {
	dir := filepath.Dir(c.sessionLock.Name())
	told, badLimit := false, ""
	for {
		if n, err := bridgeLimit(c.host); err == nil {
			c.maxBridges = n
		} else if err.Error() != badLimit {
			badLimit = err.Error()
			c.logln("keeping max-bridges %d: %v", c.maxBridges, err)
		}
		for i := 0; i < c.maxBridges; i++ {
			f, err := lockBridgeFile(filepath.Join(dir, fmt.Sprintf("slot-%d", i)), syscall.LOCK_NB)
			if !errors.Is(err, syscall.EWOULDBLOCK) {
				if told && err == nil {
					c.logln("got a connection slot")
				}
				return f, err
			}
		}
		if !told {
			told = true
			msg := fmt.Sprintf("all %d connection slots to %s are in use; waiting (raise it with a line "+
				"\"%s max-bridges N\" in ~/.config/cove-remote/hosts)", c.maxBridges, c.host, c.host)
			c.logln("%s", msg)
			// Lift the prediction overlay around the line, as every other stdout write does.
			c.outMu.Lock()
			os.Stdout.Write(c.pred.clear())
			fmt.Fprintf(os.Stdout, "\r\ncove-remote: %s\r\n", msg) // the tty is raw by now
			os.Stdout.Write(c.pred.refresh(true))
			c.outMu.Unlock()
		}
		time.Sleep(time.Second + rand.N(time.Second))
	}
}

// The supervisor owns ssh. Closing the control pipe (also automatic on
// SIGKILL or exec of attach) tells it to kill and reap ssh. It inherits both
// locks so a replacement cannot start before the orphan has been reaped.
func superviseSSH(args []string) error {
	control := os.NewFile(3, "attach")
	for fd := 3; fd <= 5; fd++ {
		syscall.CloseOnExec(fd)
	}
	cmd := exec.Command("ssh", args...)
	cmd.Stdin, cmd.Stdout, cmd.Stderr = os.Stdin, os.Stdout, os.Stderr
	if err := cmd.Start(); err != nil {
		return err
	}
	os.Stdin.Close()
	os.Stdout.Close()
	go func() {
		var buf [1]byte
		control.Read(buf[:])
		cmd.Process.Kill()
	}()
	if err := cmd.Wait(); err != nil {
		var ee *exec.ExitError
		if errors.As(err, &ee) && ee.ExitCode() > 0 {
			os.Exit(ee.ExitCode()) // preserve ssh's 255 for host wake detection
		}
		return err
	}
	return nil
}

type localBridge struct {
	control *os.File
	input   *os.File
	output  *os.File
	done    chan struct{}
	err     error // after done
}

func startLocalBridge(session, slot, log *os.File, args ...string) (*localBridge, error) {
	self, err := os.Executable()
	if err != nil {
		return nil, err
	}
	cmd := exec.Command(self, append([]string{"supervise-ssh"}, args...)...)
	cmd.SysProcAttr = &syscall.SysProcAttr{Setsid: true} // survive signals to the termling's group
	control, stop, err := os.Pipe()
	if err != nil {
		return nil, err
	}
	defer control.Close()
	cmd.ExtraFiles = []*os.File{control, session, slot}
	in, w, err := os.Pipe()
	if err != nil {
		stop.Close()
		return nil, err
	}
	defer in.Close()
	r, out, err := os.Pipe()
	if err != nil {
		stop.Close()
		w.Close()
		return nil, err
	}
	defer out.Close()
	cmd.Stdin, cmd.Stdout, cmd.Stderr = in, out, log
	if err := cmd.Start(); err != nil {
		stop.Close()
		w.Close()
		r.Close()
		return nil, err
	}
	b := &localBridge{control: stop, input: w, output: r, done: make(chan struct{})}
	go func() {
		b.err = cmd.Wait()
		close(b.done)
	}()
	return b, nil
}

func (b *localBridge) stop() {
	if b != nil {
		b.control.Close()
		<-b.done
	}
}
