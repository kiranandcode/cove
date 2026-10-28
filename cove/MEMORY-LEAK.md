# Background directory-scan leak, 2026-10-24

Cove PID 52550 had a 24.6 GiB physical footprint after approximately seven days.
`vmmap -summary` attributed about 23 GiB to malloc and counted approximately
410.5 million allocations. Sampling allocation counts over 174 seconds showed
roughly 774 additional allocations per second. Graphics were a small fraction
of the footprint. The machine had 24 GB RAM and approximately 28 GB swap in use.

## Cause

`Cove._reconcile_async()` scanned `/tmp/cove` every 0.4 seconds through
`WorkerThreadPool`. Godot 4.6.2 on macOS creates autoreleased Cocoa objects in
`DirAccessMacOS::fix_unicode_name()` and `is_hidden()` for directory entries.
Those functions have no local autorelease pool. Repeated enumeration on
persistent pool threads retained approximately 20 KB per scan in reproduction.
At 2.5 scans/second this is approximately 4 GB/day, consistent with the live
process's growth. Engine-reported static memory stayed flat during the probes.

Source inspected:
https://github.com/godotengine/godot/blob/4.6.2-stable/platform/macos/dir_access_macos.mm

## Reproduction

Separate headless Godot processes enumerated `/tmp/cove` once per frame.
Measured peak physical footprint with `/usr/bin/time -l`:

| Method | 200 scans | 2,000 scans |
| --- | ---: | ---: |
| Persistent WorkerThreadPool task | 45,663,000 bytes | 81,117,952 bytes |
| Main thread | 41,632,536 bytes | 41,698,072 bytes |
| Fresh Thread per scan | — | 41,714,456 bytes |
| Worker running /bin/ls subprocess | — | 41,747,224 bytes |

The short-lived thread took 14.13 seconds for 2,000 scans, versus 14.01 seconds
for the pool. Native drag-status polling, process-liveness checks, and terminal
frame-header reads did not show growth in separate 100,000-iteration probes.
An isolated renderer also had stable engine memory over 1,500 frames.
The live process was neither restarted nor modified during diagnosis.

## Fix

Use a fresh Thread for each asynchronous scan. Thread exit releases Cocoa
thread-local temporaries. Join completed scans before applying their returned
ID array on the main thread; join any pending scan during shutdown. Preserve
the existing state-file worker. This also removes the shared `_rc_ids` buffer.

Validation: `tests/test_reconcile.gd` passes 30 scans, checking that scans cannot
overlap and each completed result is applied once. The 2,000-scan probe above
verifies the memory behavior of the replacement. Relaunch Cove to load this
source change and release the old process's accumulated allocations. No system
reboot or kitty restart is required.

Raw probe scripts and measurements were collected in `/tmp/cove-memory-probe`;
that temporary directory may disappear on reboot.
