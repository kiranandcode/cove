import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path


AUTO = Path(__file__).resolve().parents[1] / 'cove-remote-auto.sh'


class RemoteAutoTest(unittest.TestCase):
    def test_concurrent_viewers_launch_each_shadow_once(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / 'config.json').write_text('{"sync":{"peers":[{"name":"peer"}]}}')
            wwid = root / 'wwid'
            wwid.write_text('#!/bin/sh\nprintf "w1\\nw1\\nw2\\n"\n')
            kitten = root / 'kitten'
            kitten.write_text('''#!/bin/sh
cd "$KITTY_COVE_DIR" || exit 1
case "$4" in
    ls)
        if [ -f launched ]; then
            if [ ! -f ls-failed ]; then touch ls-failed; exit 1; fi
            touch relisted
            echo '[{"tabs":[{"windows":[{"id":1,"title":"renamed","user_vars":{"cove_remote_shadow":"◈ w1 @ peer"}},{"id":2,"title":"◈ w2 @ peer"}]}]}]'
        else
            echo '[]'
        fi ;;
    launch)
        echo "$*" >> launched
        echo 1 ;;
esac
''')
            kitten.chmod(0o755)
            wwid.chmod(0o755)
            env = dict(os.environ, HOME=tmp, KITTY_COVE_DIR=tmp, WWID_HOME=tmp, WWID=str(wwid),
                       COVE_KITTEN=str(kitten), COVE_REMOTE_INTERVAL='0.05')
            viewers = []
            try:
                for _ in range(4):
                    viewers.append(subprocess.Popen([AUTO], env=env))
                deadline = time.monotonic() + 10
                while not (root / 'relisted').exists():
                    self.assertLess(time.monotonic(), deadline, 'viewer did not reconcile')
                    time.sleep(0.05)
                self.assertEqual(sum(p.poll() is None for p in viewers), 1)
                time.sleep(0.25)
                launches = (root / 'launched').read_text().splitlines()
                self.assertEqual(len(launches), 2, launches)
                for line, key in zip(launches, ('w1', 'w2')):
                    self.assertIn(f'--var cove_remote_shadow=◈ {key} @ peer', line)
            finally:
                for p in viewers:
                    p.terminate()
                for p in viewers:
                    p.wait(timeout=5)
