#!/usr/bin/env python3
"""Install the Cove hooks for Claude Code and Codex on this machine. Idempotent.

Copies cove-notify.sh / cove-activity.sh / cove-hello.sh / cove-limit.sh into ~/.claude/hooks and
registers them in ~/.claude/settings.json and ~/.codex/config.toml. Run it on
every host that runs termlings (cove-remote hosts too): without the hooks an
agent there that stops or asks permission never reaches the Cove's notify.jsonl.

Codex gates new hooks behind a trust review: the next `codex` start asks you to
approve them once.
"""
import json, os, re, shutil, sys

HERE = os.path.dirname(os.path.abspath(__file__))
HOME = os.path.expanduser("~")
HOOKS = os.path.join(HOME, ".claude", "hooks")
NOTIFY = "$HOME/.claude/hooks/cove-notify.sh"
ACTIVITY = "$HOME/.claude/hooks/cove-activity.sh"
HELLO = "$HOME/.claude/hooks/cove-hello.sh"
LIMIT = "$HOME/.claude/hooks/cove-limit.sh"

CLAUDE = {
    "Stop": [NOTIFY, ACTIVITY + " idle"],
    "Notification": [NOTIFY, ACTIVITY + " idle"],
    "UserPromptSubmit": [ACTIVITY + " working"],
    "SessionStart": [HELLO],
    "StopFailure": [LIMIT],   # usage limits: which account ran out (cove_profiles.py)
}
# Codex: a turn ending or an approval prompt pings the Cove.
CODEX = {"Stop": [NOTIFY], "PermissionRequest": [NOTIFY]}


def copy_scripts():
    os.makedirs(HOOKS, exist_ok=True)
    for name in ("cove-notify.sh", "cove-activity.sh", "cove-hello.sh", "cove-limit.sh"):
        src = os.path.join(HERE, name)
        if not os.path.exists(src):
            continue
        dst = os.path.join(HOOKS, name)
        if os.path.realpath(src) != os.path.realpath(dst):
            shutil.copyfile(src, dst)
        os.chmod(dst, 0o755)


def claude_settings():
    path = os.path.join(HOME, ".claude", "settings.json")
    data = json.load(open(path)) if os.path.exists(path) else {}
    hooks = data.setdefault("hooks", {})
    added = []
    for event, cmds in CLAUDE.items():
        groups = hooks.setdefault(event, [])
        have = {h.get("command", "") for g in groups for h in g.get("hooks", [])}
        for cmd in cmds:
            if not any(cmd.split()[0].split("/")[-1] in h for h in have):
                if not groups:
                    groups.append({"hooks": []})
                groups[0].setdefault("hooks", []).append({"type": "command", "command": cmd})
                added.append("%s: %s" % (event, cmd))
    if added:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(data, f, indent=2)
            f.write("\n")
        os.replace(tmp, path)
    return added


def codex_config():
    path = os.path.join(HOME, ".codex", "config.toml")
    if not os.path.isdir(os.path.dirname(path)):
        return []
    text = open(path).read() if os.path.exists(path) else ""
    added = []
    for event, cmds in CODEX.items():
        for cmd in cmds:
            # Codex runs the command through a shell, but spell $HOME out: the
            # trust review shows it verbatim.
            full = cmd.replace("$HOME", HOME)
            block = re.search(r"(?ms)^\[\[hooks\.%s\]\]\n(.*?)(?=^\[(?!\[hooks\.%s\.hooks\]\])|\Z)"
                              % (event, event), text)
            if block and full in block.group(0):
                continue
            entry = '[[hooks.%s.hooks]]\ntype = "command"\ncommand = "%s"\n\n' % (event, full)
            if block:
                end = block.end()
                text = text[:end] + entry + text[end:]
            else:
                # A new event table goes before [hooks.state] (or at the end).
                at = text.find("\n[hooks.state]")
                new = "[[hooks.%s]]\n\n%s" % (event, entry)
                text = text + "\n" + new if at == -1 else text[:at + 1] + new + text[at + 1:]
            added.append("%s: %s" % (event, full))
    if added:
        tmp = path + ".tmp"
        with open(tmp, "w") as f:
            f.write(text)
        os.replace(tmp, path)
    return added


def main():
    copy_scripts()
    for line in claude_settings():
        print("claude  " + line)
    for line in codex_config():
        print("codex   " + line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
