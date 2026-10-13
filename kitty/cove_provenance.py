#!/usr/bin/env python
# The writemacs provenance marker on text copied out of a Cove agent termling.
#
# Vibemacs (writemacs prov) reads an extra pasteboard type beside the text:
# org.writemacs.provenance = {"v":1,"actor":...,"source":...,"sha256":<hex of
# the UTF-8 text>}. A yank whose text matches the hash becomes a `generated`
# span by that actor. Here the actor is the termling's cove session
# (cove-<digits>, the abduco session name) and the source is "cove".
#
# Only agent termlings get it: a window in cove mode whose abduco session runs
# claude, codex or opencode (the same rule as Cove.gd's _scan_sessions). Plain
# shells, and every terminal outside the Cove, copy plain text as before.

import json
import os
import re
from collections import defaultdict
from contextlib import suppress
from hashlib import sha256
from typing import TYPE_CHECKING

from .constants import is_macos

if TYPE_CHECKING:
    from .window import Window

MARKER_TYPE = 'org.writemacs.provenance'
AGENTS = ('claude', 'codex', 'opencode')
SESSION_RE = re.compile(r'^cove-\d+$')


def _session_of(argv: list[str]) -> str:
    if not argv or not os.path.basename(argv[0]).endswith('abduco'):
        return ''
    for tok in argv[1:]:
        if SESSION_RE.match(tok):
            return tok
    return ''


def _agent_in(argv: list[str]) -> str:
    # The program itself, or the script a node/bun/python interpreter runs.
    # Matching names, not substrings, so `vim ~/.claude/x` in a shell is no agent.
    names = [os.path.basename(a) for a in argv[:2]]
    if len(names) > 1 and names[1] == 'cove-wake.py' and len(argv) > 2:
        return argv[2] if argv[2] in AGENTS else ''  # a sleeping agent's last screen
    for n in names:
        n = re.sub(r'\.(js|mjs|cjs)$', '', n)
        if n in AGENTS:
            return n
    return ''


def agent_session(window: 'Window') -> str:
    ''' The cove session of the agent termling this window shows, or '' '''
    if not is_macos or not os.environ.get('KITTY_COVE'):
        return ''
    from .fast_data_types import cmdline_of_process, get_all_processes, ppid_of_process
    try:
        sess = _session_of(cmdline_of_process(window.child.pid))  # the abduco client
    except Exception:
        return ''
    if not sess:
        return ''
    # cove-remote: the agent runs on another Mac; the relay writes what it is.
    with suppress(Exception):
        with open(os.path.join(os.environ.get('KITTY_COVE_DIR') or '/tmp/cove', 'remote', sess + '.json')) as f:
            return sess if json.load(f).get('agent') in AGENTS else ''
    # The abduco master (not the attach client) is the parent of the shell
    # subtree that the agent runs in.
    kids: defaultdict[int, list[int]] = defaultdict(list)
    masters = []
    for p in get_all_processes():
        with suppress(Exception):
            kids[ppid_of_process(p)].append(p)
    for p in kids.get(1, ()):
        with suppress(Exception):
            if _session_of(cmdline_of_process(p)) == sess:
                masters.append(p)
    stack = [k for m in masters for k in kids.get(m, ())]
    seen: set[int] = set()
    while stack and len(seen) < 512:
        p = stack.pop()
        if p in seen:
            continue
        seen.add(p)
        with suppress(Exception):
            if _agent_in(cmdline_of_process(p)):
                return sess
        stack.extend(kids.get(p, ()))
    return ''


def marker_for(window: 'Window | None', text: bytes) -> bytes | None:
    if window is None:
        return None
    sess = agent_session(window)
    if not sess:
        return None
    return json.dumps({'v': 1, 'actor': sess, 'source': 'cove', 'sha256': sha256(text).hexdigest()}, separators=(',', ':')).encode()
