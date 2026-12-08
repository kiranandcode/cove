package main

import (
	"errors"
	"os"
	"os/exec"
	"path/filepath"
	"slices"
	"strconv"
	"strings"
	"syscall"
	"testing"
	"time"
)

func TestBridgeBackoff(t *testing.T) {
	var b bridgeBackoff
	for _, low := range []time.Duration{1, 2, 4, 8, 16, 32, 45, 45} {
		delay := b.next(29 * time.Second)
		if delay < low*time.Second || delay >= min(2*low, 60)*time.Second {
			t.Fatalf("backoff %v at step %d", delay, low)
		}
	}
	if delay := b.next(30 * time.Second); delay < time.Second || delay >= 2*time.Second {
		t.Fatalf("backoff after a stable welcome: %v", delay)
	}
}

// Run real attach processes against a private HOME and an ssh stand-in. Keep
// stdin open as it would be in a termling. No network or live Cove is used.
// The stand-in plays a host whose cove-remote predates the link (`mux` is a
// usage error), so these exercise attach's direct-ssh fallback.
func attachHome(t *testing.T, ssh string) string {
	return testHome(t, `case "$*" in *" mux") printf 'usage:\n  cove-remote attach\n'; exit 2;; esac
`+ssh)
}

// testHome is a private HOME with ssh as its ssh; its links die with the test.
func testHome(t *testing.T, ssh string) string {
	t.Helper()
	home := t.TempDir()
	t.Cleanup(func() {
		pids, _ := filepath.Glob(filepath.Join(home, ".cache", "cove-link", "*.pid"))
		for _, p := range pids {
			b, _ := os.ReadFile(p)
			if pid, err := strconv.Atoi(strings.TrimSpace(string(b))); err == nil && pid > 0 {
				syscall.Kill(pid, syscall.SIGKILL)
			}
		}
	})
	config := filepath.Join(home, ".config", "cove-remote")
	if err := os.MkdirAll(config, 0o700); err != nil {
		t.Fatal(err)
	}
	if err := os.WriteFile(filepath.Join(home, "ssh"), []byte("#!/bin/sh\n"+ssh), 0o700); err != nil {
		t.Fatal(err)
	}
	return home
}

func attachTestClient(t *testing.T, home, host, session, name string) *exec.Cmd {
	t.Helper()
	cmd := exec.Command(testBin, "attach", "--session", session, host)
	cmd.Env = append(os.Environ(), "HOME="+home, "TMPDIR="+home, "PATH="+home+":"+os.Getenv("PATH"),
		"CLIENT="+name, "COVE_SESSION=", "COVE_REMOTE_RESUME=")
	in, err := cmd.StdinPipe()
	if err != nil {
		t.Fatal(err)
	}
	if err := cmd.Start(); err != nil {
		t.Fatal(err)
	}
	t.Cleanup(func() {
		in.Close()
		if cmd.ProcessState == nil {
			cmd.Process.Kill()
			cmd.Wait()
		}
	})
	return cmd
}

func TestAttachPacesFailedRoutes(t *testing.T) {
	home := attachHome(t, `touch "$HOME/try-$$"
exit 255
`)
	if err := os.WriteFile(filepath.Join(home, ".config/cove-remote/routes"), []byte("host lan tail\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	attachTestClient(t, home, "host", "sess", "client")
	var files []string
	waitFor(t, "three ssh attempts", func() bool {
		files, _ = filepath.Glob(filepath.Join(home, "try-*"))
		return len(files) >= 3
	})
	var attempts []time.Time
	for _, f := range files {
		st, err := os.Stat(f)
		if err != nil {
			t.Fatal(err)
		}
		attempts = append(attempts, st.ModTime())
	}
	slices.SortFunc(attempts, time.Time.Compare)
	for i, minimum := range []time.Duration{time.Second, 2 * time.Second} {
		if gap := attempts[i+1].Sub(attempts[i]); gap < minimum {
			t.Fatalf("ssh attempts %d and %d only %v apart", i+1, i+2, gap)
		}
	}
}

// The first ssh closes its output but remains alive, ignoring stdin. Before
// starting another bridge, attach must terminate and reap that process.
func TestAttachReapsBeforeRetry(t *testing.T) {
	home := attachHome(t, `if [ -s "$HOME/previous" ]; then
    if kill -0 "$(cat "$HOME/previous")" 2>/dev/null; then touch "$HOME/overlap"; fi
    touch "$HOME/retried"
fi
echo $$ > "$HOME/previous"
exec 1>&-
exec sleep 300
`)
	attachTestClient(t, home, "host", "sess", "stuck")
	waitFor(t, "retry after ssh closed stdout", func() bool {
		_, err := os.Stat(filepath.Join(home, "retried"))
		return err == nil
	})
	if _, err := os.Stat(filepath.Join(home, "overlap")); !errors.Is(err, os.ErrNotExist) {
		t.Fatal("old ssh was still alive on retry")
	}
}

func TestAttachLimitsAndReapsBridges(t *testing.T) {
	home := attachHome(t, `echo $$ >> "$HOME/$CLIENT.pids"
exec sleep 300
`)
	if err := os.WriteFile(filepath.Join(home, ".config/cove-remote/hosts"), []byte("host max-bridges 2\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	pids := func(name string) []string {
		data, _ := os.ReadFile(filepath.Join(home, name+".pids"))
		return strings.Fields(string(data))
	}
	start := func(host, session, name string) *exec.Cmd {
		return attachTestClient(t, home, host, session, name)
	}
	waitSSH := func(name string) int {
		waitFor(t, name+" ssh", func() bool { return len(pids(name)) != 0 })
		pid, err := strconv.Atoi(pids(name)[0])
		if err != nil {
			t.Fatal(err)
		}
		return pid
	}
	stop := func(cmd *exec.Cmd, sig syscall.Signal, sshPID int) {
		if err := cmd.Process.Signal(sig); err != nil {
			t.Fatal(err)
		}
		err := cmd.Wait()
		if sig == syscall.SIGTERM && err != nil {
			t.Fatal(err)
		}
		waitFor(t, "ssh reaped", func() bool { return errors.Is(syscall.Kill(sshPID, 0), syscall.ESRCH) })
	}

	owner := start("host", "s1", "owner")
	first := waitSSH("owner")
	duplicate := start("HOST", "s1", "duplicate")
	second := start("host", "s2", "second")
	secondPID := waitSSH("second")
	start("host", "s3", "queued")
	start("other", "s1", "independent")
	waitSSH("independent")
	time.Sleep(2100 * time.Millisecond)
	if len(pids("queued"))+len(pids("duplicate")) != 0 {
		t.Fatal("ssh started despite session or host contention")
	}
	stop(second, syscall.SIGTERM, secondPID)
	waitSSH("queued")
	if len(pids("duplicate")) != 0 {
		t.Fatal("a freed host slot admitted a duplicate session")
	}
	stop(owner, syscall.SIGKILL, first)
	stop(duplicate, syscall.SIGTERM, waitSSH("duplicate"))
}

// A client waiting for a slot re-reads max-bridges, so raising the limit admits it
// without anyone else letting go.
func TestWaitingClientSeesRaisedLimit(t *testing.T) {
	home := attachHome(t, `echo $$ >> "$HOME/$CLIENT.pids"
exec sleep 300
`)
	hosts := filepath.Join(home, ".config/cove-remote/hosts")
	if err := os.WriteFile(hosts, []byte("host max-bridges 1\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	pids := func(name string) []string {
		data, _ := os.ReadFile(filepath.Join(home, name+".pids"))
		return strings.Fields(string(data))
	}
	first := attachTestClient(t, home, "host", "s1", "first")
	waitFor(t, "first ssh", func() bool { return len(pids("first")) != 0 })
	second := attachTestClient(t, home, "host", "s2", "second")
	time.Sleep(2100 * time.Millisecond)
	if len(pids("second")) != 0 {
		t.Fatal("ssh started past max-bridges 1")
	}
	if err := os.WriteFile(hosts, []byte("host max-bridges 2\n"), 0o600); err != nil {
		t.Fatal(err)
	}
	waitFor(t, "second ssh after raising the limit", func() bool { return len(pids("second")) != 0 })
	for _, cmd := range []*exec.Cmd{first, second} {
		_ = cmd.Process.Signal(syscall.SIGTERM)
		_ = cmd.Wait()
	}
}
