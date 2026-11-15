package main

import (
	"encoding/json"
	"os"
	"os/exec"
	"path/filepath"
	"strings"
	"syscall"
	"testing"
	"time"
)

// local-send types text and then Enter into a running session, and leaves the
// pty's size and the other clients alone.
func TestLocalSendTypesTextThenEnter(t *testing.T) {
	home, err := os.MkdirTemp("/tmp", "crl")
	if err != nil {
		t.Fatal(err)
	}
	env := append(os.Environ(), "HOME="+home, "SHELL=/bin/sh", "COVE_REMOTE_NO_CAFFEINATE=1", "ENV=", "PS1=$ ")
	dir := filepath.Join(home, ".cache", "cove-remote", "ap-2")
	t.Cleanup(func() {
		if b, err := os.ReadFile(filepath.Join(dir, "info.json")); err == nil {
			var info struct{ Pid, Daemon int }
			json.Unmarshal(b, &info)
			syscall.Kill(-info.Pid, syscall.SIGHUP)
			syscall.Kill(info.Daemon, syscall.SIGTERM)
		}
		time.Sleep(100 * time.Millisecond)
		os.RemoveAll(home)
	})
	run := func(args ...string) (string, error) {
		cmd := exec.Command(testBin, args...)
		cmd.Env = env
		out, err := cmd.CombinedOutput()
		return string(out), err
	}
	// Raw mode with no echo: the program sees exactly the bytes sent, so a
	// separate "\r" after the text shows up as its own read.
	prog := `stty raw -echo; while :; do c=$(dd bs=64 count=1 2>/dev/null | od -An -c | tr -s ' '); echo "got[$c]"; done`
	if out, err := run("start", "--session", "ap-2", "--cwd", home, "--", "sh", "-c", prog); err != nil {
		t.Fatalf("start: %v\n%s", err, out)
	}
	mac := newClientFor(t, dir, "ap-2", "mac", false, 90, 25)
	time.Sleep(300 * time.Millisecond) // stty has run
	out, err := run("local-send", "--pause", "300ms", "ap-2", "carry on")
	if err != nil {
		t.Fatalf("local-send: %v\n%s", err, out)
	}
	waitFor(t, "the text and then Enter, as two reads", func() bool {
		s := mac.text()
		i := strings.Index(s, "got[ c a r r y o n")
		// (sh's echo turns od's `\r` into a real carriage return.)
		return i >= 0 && strings.Contains(s[i:], "got[ \r")
	})
	if cols, rows, n := status(t, dir); cols != 90 || rows != 25 || n != 1 {
		t.Errorf("after local-send: size %dx%d, %d clients; want 90x25 and the Mac alone", cols, rows, n)
	}
	if out, err := run("local-send", "no-such", "x"); err == nil || !strings.Contains(out, "no session") {
		t.Errorf("sending to a missing session: %v %s", err, out)
	}
	if out, err := run("local-send", "../etc", "x"); err == nil || !strings.Contains(out, "bad session") {
		t.Errorf("a bad session name: %v %s", err, out)
	}
}
