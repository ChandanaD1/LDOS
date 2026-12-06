#!/usr/bin/env python3
"""
guards.py -- checks that run at the START of an experiment, so a wrong setup stops with one
clear message instead of producing (or wasting) a pile of bad runs.

  require_kernel("6.18")                    refuse to run on any other kernel
  ensure_built()                            compile memhog and filler if their binary is missing
                                            or older than the .c file
  stop_after_repeated_failures(problems)    optional: stop a long run once runs keep failing outright

Put this file next to common.py and the experiment scripts.
"""
import os
import shutil
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# program name -> extra compiler flags (memhog uses threads)
PROGRAMS = {"memhog": ["-pthread"], "filler": []}

_consecutive_failures = 0


def require_kernel(prefix="6.18"):
    """Stop unless the running kernel's version starts with `prefix`.
    Escape hatch for harness testing only:  sudo env ALLOW_ANY_KERNEL=1 python3 exp3.py --quick"""
    release = os.uname().release
    if release.startswith(prefix):
        print("kernel check: %s" % release, flush=True)
        return
    if os.environ.get("ALLOW_ANY_KERNEL") == "1":
        print("WARNING: this node runs kernel %s, not %s*. ALLOW_ANY_KERNEL=1 is set, so the run "
              "continues, but results from this node are NOT valid for the project." % (release, prefix),
              flush=True)
        return
    sys.exit("This node runs kernel %s, but the experiments need %s*. Stopping before anything is "
             "changed.\n(To test the harness only, run: sudo env ALLOW_ANY_KERNEL=1 python3 <script> ...)"
             % (release, prefix))


def ensure_built(*names):
    """Compile each program (default: all of PROGRAMS) if its binary is missing, not executable,
    or older than its .c file."""
    for name in (names or PROGRAMS):
        src = os.path.join(HERE, name + ".c")
        exe = os.path.join(HERE, name)
        if not os.path.exists(src):
            if os.path.exists(exe):
                continue                                  # no source here, but a binary exists: use it
            sys.exit("Neither %s nor a compiled %s exists." % (src, name))
        if (os.path.exists(exe) and os.access(exe, os.X_OK)
                and os.path.getmtime(exe) >= os.path.getmtime(src)):
            continue                                      # up to date
        if not shutil.which("gcc"):
            sys.exit("gcc is not installed (needed to build %s). Run: sudo apt install -y build-essential"
                     % name)
        print("building %s ..." % name, flush=True)
        r = subprocess.run(["gcc", "-O2", "-Wall"] + PROGRAMS[name] + ["-o", exe, src],
                           capture_output=True, text=True)
        if r.returncode != 0:
            sys.exit("Compiling %s.c failed:\n%s" % (name, r.stderr))
        if r.stderr.strip():
            print(r.stderr, flush=True)                   # compiler warnings


def stop_after_repeated_failures(problems, limit=2):
    """Call after every run with that run's list of problems. If `limit` runs in a row failed to
    run at all (a 'run failed: ...' problem), stop instead of burning through the remaining runs."""
    global _consecutive_failures
    if any(p.startswith("run failed") for p in problems):
        _consecutive_failures += 1
        if _consecutive_failures >= limit:
            sys.exit("%d runs in a row failed to run at all (see the messages above), so the "
                     "remaining runs were skipped." % limit)
    else:
        _consecutive_failures = 0