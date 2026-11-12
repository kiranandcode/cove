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

func TestStartHelloQuotesTheCommand(t *testing.T) {
	dir := t.TempDir()
	h, err := startHello("ap-12", "plat-smt baseline", dir, 0, 0, []string{"env", "A=1", "claude", "it's a \"prompt\""})
	if err != nil {
		t.Fatal(err)
	}
	if want := `env A=1 claude 'it'\''s a "prompt"'`; h.Cmd != want {
		t.Errorf("cmd %q, want %q", h.Cmd, want)
	}
	if h.Resume != -1 || h.Name != "plat-smt baseline" || h.Env["COVE_SESSION"] != "ap-12" || h.Env["COVE"] != "1" {
		t.Errorf("hello %+v", h)
	}
	if _, err := startHello("bad name", "", dir, 0, 0, nil); err == nil {
		t.Error("a bad session name was accepted")
	}
	if _, err := startHello("ok", "", filepath.Join(dir, "missing"), 0, 0, nil); err == nil {
		t.Error("a missing cwd was accepted")
	}
}

// start leaves a daemon running with nobody attached; ls names it, and a
// client attaching later gets everything the program printed before.
func TestStartThenAttachReplays(t *testing.T) {
	home, err := os.MkdirTemp("/tmp", "crs")
	if err != nil {
		t.Fatal(err)
	}
	env := append(os.Environ(), "HOME="+home, "SHELL=/bin/sh", "COVE_REMOTE_NO_CAFFEINATE=1", "ENV=", "PS1=$ ")
	dir := filepath.Join(home, ".cache", "cove-remote", "ap-1")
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
	start := time.Now()
	out, err := run("start", "--session", "ap-1", "--name", "plat-smt baseline", "--cwd", home, "--", "sh", "-c", "echo early-$((6*7))")
	if err != nil {
		t.Fatalf("start: %v\n%s", err, out)
	}
	if strings.TrimSpace(out) != "ap-1" {
		t.Errorf("start printed %q", out)
	}
	if time.Since(start) > 5*time.Second {
		t.Errorf("start took %v", time.Since(start))
	}
	for _, f := range []string{"info.json", "last-activity", "status.json", "label.json"} {
		if _, err := os.Stat(filepath.Join(dir, f)); err != nil {
			t.Errorf("no %s: %v", f, err)
		}
	}
	if out, err := run("start", "--session", "ap-1", "--", "true"); err == nil {
		t.Errorf("a second start of a live session succeeded: %s", out)
	}
	waitFor(t, "ls to list it", func() bool {
		out, _ := run("local-ls")
		return strings.Contains(out, "ap-1") && strings.Contains(out, "plat-smt baseline") && strings.Contains(out, "running")
	})
	time.Sleep(300 * time.Millisecond) // let the program print with nobody attached
	_, _, n := status(t, dir)
	if n != 0 {
		t.Errorf("%d clients attached after start", n)
	}
	mac := newClientFor(t, dir, "ap-1", "mac", false, 100, 30)
	waitFor(t, "the replay of the early output", func() bool { return strings.Contains(mac.text(), "early-42") })
	mac.typ("echo later-$((5+5))\r")
	waitFor(t, "the shell after the command", func() bool { return strings.Contains(mac.text(), "later-10") })
}
