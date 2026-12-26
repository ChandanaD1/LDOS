#!/usr/bin/env python3
"""
pressure_env.py -- helpers for the memory-pressure experiments (pressure.py):
  * swap handling: setup, listing, reset
  * filler: holds RAM on one node so memhog faces pressure
  * swapager: pins or scatters swap slots (small swap, or aged swap)
  * leftover cleanup and waiting for memory to come back
"""
import os
import subprocess
import time

from common import HERE, read_file, write_file

FILLER = os.path.join(HERE, "filler")
SWAPAGER = os.path.join(HERE, "swapager")
SWAP_READAHEAD = "/proc/sys/vm/page-cluster"


def setup_swap_environment(page_cluster=0):
    """Done ONCE per swap experiment. page-cluster is log2 of how many neighbouring pages the kernel
    reads on a swap-in; 0 means each swap-in reads exactly one 4 KB page."""
    write_file(SWAP_READAHEAD, page_cluster)
    print("setup: page-cluster=%s" % read_file(SWAP_READAHEAD))


def swap_devices():
    """(name, size_kb, used_kb) for every active swap area, from /proc/swaps."""
    out = []
    for line in read_file("/proc/swaps", "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 4:
            out.append((parts[0], int(parts[2]), int(parts[3])))
    return out


def swap_disk_name():
    """Short name of the first swap device as /proc/diskstats lists it (e.g. 'sdb1'), or None."""
    devices = swap_devices()
    return os.path.basename(os.path.realpath(devices[0][0])) if devices else None


def swap_disk_is_rotational():
    """'1' = spinning disk, '0' = SSD/RAM-like, 'n/a' = unknown. The kernel allocates swap slots differently for the
    two kinds, so results from different kinds of devices must not be mixed."""
    name = swap_disk_name()
    if not name:
        return "n/a"
    sysdir = os.path.realpath("/sys/class/block/" + name)
    if os.path.exists(os.path.join(sysdir, "partition")):      # a partition: the flag lives on the whole disk
        sysdir = os.path.dirname(sysdir)
    return read_file(os.path.join(sysdir, "queue", "rotational"))


def disk_latency_probe(seconds=20, span_mb=3500):
    """Control measurement of the swap DEVICE alone: average time of random 4 KB reads (O_DIRECT, so the page cache
    is bypassed) in the first span_mb of the swap partition, where swap data lives. Run while swap is empty and no
    experiment is running. If THP-on runs systematically show a slower device here, the device (or the run order)
    explains the difference, not THP. Returns milliseconds per read, or None if it could not be measured."""
    import mmap
    import random
    devices = swap_devices()
    if not devices:
        return None
    try:
        fd = os.open(devices[0][0], os.O_RDONLY | os.O_DIRECT)
    except OSError:
        return None
    buf = mmap.mmap(-1, 4096)                                  # page-aligned buffer, as O_DIRECT requires
    rng, n, spent = random.Random(1), 0, 0.0
    end = time.time() + seconds
    try:
        while time.time() < end:
            off = rng.randrange(span_mb * 256) * 4096          # a random 4 KB-aligned offset
            t = time.time()
            os.preadv(fd, [buf], off)
            spent += time.time() - t
            n += 1
    except OSError:
        return None
    finally:
        os.close(fd)
    return 1000.0 * spent / n if n else None


def reset_swap():
    """Empty the swap area: swap off, then swap the same device(s) back on. Run it only when no
    program is using swap. Raises RuntimeError if it cannot restore swap."""
    devices = [name for name, _, _ in swap_devices()]
    if not devices:
        raise RuntimeError("no swap is active, but this experiment needs swap on")
    r = subprocess.run(["swapoff", "-a"], capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("swapoff -a failed: " + r.stderr.strip())
    for name in devices:
        r = subprocess.run(["swapon", name], capture_output=True, text=True)
        if r.returncode != 0:
            raise RuntimeError("swapon %s failed: %s" % (name, r.stderr.strip()))
    used = sum(u for _, _, u in swap_devices())
    if used != 0:
        raise RuntimeError("swap is not empty after the reset (%d kB used)" % used)


def node_free_mb(node=0):
    """Free memory of one NUMA node in MB."""
    for line in read_file("/sys/devices/system/node/node%d/meminfo" % node, "").splitlines():
        parts = line.split()
        if len(parts) >= 4 and parts[2] == "MemFree:":
            return int(parts[3]) / 1024.0
    return None


def oom_count():
    """How many 'out of memory' messages the kernel log holds (to detect an out-of-memory kill)."""
    r = subprocess.run("dmesg 2>/dev/null | grep -ci 'out of memory'", shell=True, capture_output=True, text=True)
    try:
        return int(r.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return 0


def cleanup_leftovers():
    """Stop anything a previous (interrupted) run may have left behind."""
    for args in (["pkill", "-x", "memhog"], ["pkill", "-x", "filler"], ["pkill", "-f", "sampler.py"],
                 ["pkill", "-x", "swapager"]):
        subprocess.run(args, capture_output=True)
    time.sleep(1)


def start_filler(target_free_mb, node=0):
    """Start the filler on `node`; returns (process, what it printed) once it prints READY."""
    cmd = ["numactl", "--cpunodebind=%d" % node, "--membind=%d" % node,
           FILLER, "--node", str(node), "--target-free-mb", str(int(target_free_mb))]
    p = subprocess.Popen(cmd, stdout=subprocess.PIPE, text=True)
    info = {}
    for line in p.stdout:
        line = line.strip()
        if "=" in line:
            key, val = line.split("=", 1)
            try:
                info[key] = float(val)
            except ValueError:
                info[key] = val
        if line == "READY":
            return p, info
    p.wait()
    raise RuntimeError("the filler exited before it was ready (exit code %s)" % p.returncode)


def stop_filler(p):
    if p is None:
        return
    if p.poll() is None:
        p.terminate()
        try:
            p.wait(timeout=120)
        except subprocess.TimeoutExpired:
            p.kill()
            p.wait()


def wait_for_free(node, at_least_mb, timeout_s=180):
    """Wait until the node's free memory has come back (memory is returned a little after a program exits)."""
    start = time.time()
    while time.time() - start < timeout_s:
        free = node_free_mb(node)
        if free is not None and free >= at_least_mb:
            return True
        time.sleep(2)
    print("warning: node %d free memory did not recover within %d s" % (node, timeout_s))
    return False


def pressure_state_text(node=0):
    """Text for config.txt: the node's memory, its watermarks (the free-memory thresholds that wake
    background reclaim), and the knobs that affect swapping."""
    lines = ["", "--- node %d memory (after the filler) ---" % node,
             read_file("/sys/devices/system/node/node%d/meminfo" % node),
             "", "--- node %d zone watermarks, in 4 KB pages ---" % node]
    zone = None
    for line in read_file("/proc/zoneinfo", "").splitlines():
        if line.startswith("Node %d, zone" % node):
            zone = line.split(",", 1)[1].strip()
        elif line.startswith("Node "):
            zone = None
        elif zone and line.split()[:1] in (["min"], ["low"], ["high"], ["managed"]):
            lines.append("%s %s" % (zone, " ".join(line.split())))
    lines += ["", "--- memory knobs ---"]
    for k in ("min_free_kbytes", "watermark_scale_factor", "watermark_boost_factor",
              "swappiness", "page-cluster", "overcommit_memory"):
        lines.append("%s = %s" % (k, read_file("/proc/sys/vm/" + k)))
    return "\n".join(lines)


def append_config(path, text):
    with open(path, "a") as f:
        f.write(text + "\n")


def start_ager(keep_ppm, fill_mb, node, probe_mb=0, seed=1, timeout_s=1800):
    """Start swapager, wait for READY, return (process, dict of the key=value pairs it printed)."""
    cmd = ["numactl", "--membind=%d" % node, SWAPAGER, "--fill-mb", str(fill_mb),
           "--keep-ppm", str(keep_ppm), "--probe-mb", str(probe_mb), "--seed", str(seed)]
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True, bufsize=1)
    info, deadline = {}, time.time() + timeout_s
    for line in proc.stdout:
        line = line.strip()
        if line == "READY":
            return proc, info
        for part in line.split():
            if "=" in part:
                k, v = part.split("=", 1)
                info[k] = v
        if time.time() > deadline:
            break
    proc.kill()
    raise RuntimeError("swapager did not become ready: %r" % info)


def stop_ager(proc):
    """Kill swapager. Its exit releases the swap slots it holds, which must happen BEFORE reset_swap()."""
    if proc is not None:
        if proc.poll() is None:
            proc.kill()
        proc.wait()