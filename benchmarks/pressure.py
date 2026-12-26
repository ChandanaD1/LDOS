#!/usr/bin/env python3
"""
pressure.py -- runs memory-pressure experiments (exp3, exp4, ...) chosen by name, one after another.

Every experiment is one entry in the PRESETS table below: a name, the question it answers, and the settings
that differ from DEFAULTS. Adding an experiment means adding an entry, not writing a new script.

An experiment that was interrupted (for example because the CloudLab reservation ended) is continued by running the
same command again: runs that already finished with valid results are skipped. Adding a condition
or a repetition later (--conditions, --reps) also reuses the finished runs.

USAGE (needs sudo):
  sudo python3 pressure.py list                       # show all experiments and their questions
  sudo python3 pressure.py exp5 --quick               # 1 GB array, 60 s, 1 repetition (harness test)
  sudo python3 pressure.py exp4                       # the full experiment as defined in PRESETS
  sudo python3 -u pressure.py exp3 exp4 exp5 exp6 exp7 2>&1 | tee -a pressure_log.txt
                                                      # a queue: run one after another, and keep a log
  sudo python3 pressure.py exp3 --conditions defrag-always   # later: add one more condition to exp3
  sudo python3 pressure.py exp5 --seconds 2400        # any setting can be overridden on the command line

RESULTS: results/<exp>/<condition>/run<k>/   (results/quick/<exp>/... for --quick)
         results/<exp>/experiment.json       (the exact settings and the question of that experiment)
"""
import argparse
import json
import os
import sys
import time

import common
import pressure_env as env

# condition -> (THP enabled, defrag). With THP off the defrag knob does nothing; it is left at the default.
CONDITIONS = {
    "thp-off":       ("never",  "madvise"),
    "defrag-never":  ("always", "never"),
    "defrag-defer":  ("always", "defer"),
    "defrag-always": ("always", "always"),
}
TWO = ["thp-off", "defrag-never"]

# Every experiment uses these settings. An experiment changes only what its PRESETS entry lists.
DEFAULTS = dict(
    size_mb=8192, avail_pct=70, margin_mb=0,          # array size; memory left for it as % of the array
    seconds=1800, reps=1, conditions=TWO,
    numa_node=0, page_cluster=0,
    pin_swap_mb=0,                                    # >0: a helper occupies this much swap as one solid block
    age_ppm=1000000, age_fill_mb=7900,                # <1000000: scatter leftover 4 KB swap slots (aged swap)
    pattern="random", hot_pct=100, window_mb=1024, move_mb=256, move_every=120,
)

# "varies" says what differs from the baseline exp3; everything else is identical.
PRESETS = {
    "exp3": dict(
        title="Baseline: clean swap, uniform random access",
        varies="nothing (this is the baseline)",
        question="With swap empty, are huge pages swapped out whole, or split first?"),
    "exp4": dict(
        title="Aged swap",
        varies="swap state: 0.5% of swap slots are scattered over the whole swap area before the run",
        question="If swap is fragmented before the run, how many huge-page evictions are split, and when "
                 "(allocation step or access step)?",
        age_ppm=5000),
    "exp5": dict(
        title="Small swap and a moving hot window",
        varies="swap size (4000 MB of swap is occupied by one solid block) AND access pattern (moving window). "
               "Both change together on purpose: the spiral needs both at once.",
        question="Without artificial fragmentation, does swap run out of free 2 MB regions during the access "
                 "step, and do splits start once it does?",
        pin_swap_mb=4000, pattern="moving-hot", move_every=60),
    "exp6": dict(
        title="One hot 4 KB page inside every huge page (hot-scatter)",
        varies="access pattern: 90% of accesses go to one hot 4 KB page in each 2 MB region",
        question="When every huge page contains a hot 4 KB piece, what does it cost that reclaim can only "
                 "judge the huge page as a whole?",
        pattern="hot-scatter", hot_pct=90),
    "exp7": dict(
        title="Control for exp6: the same hot bytes packed together (hot-contig)",
        varies="access pattern: 90% of accesses go to the same amount of hot data, packed in 8 huge pages",
        question="Same amount of hot data as exp6, but concentrated in a few huge pages: how much of exp6's "
                 "cost disappears?",
        pattern="hot-contig", hot_pct=90),
}
# Control for exp5, added after the first results: it separates "huge pages were evicted" from "huge pages were split".
PRESETS["exp8"] = dict(
    title="Control for exp5: the same moving hot window, but clean swap",
    varies="swap size: swap is empty (nothing pinned), so free 2 MB regions never run out. Access pattern is the "
           "same as exp5.",
    question="Does THP-on throughput still collapse during the moving-window run when swap stays clean and no "
             "huge page is ever split? If it does, splitting is not the cause.",
    pattern="moving-hot", move_every=60)
PROBE_SECONDS = 20          # length of the control measurement of the swap device before every run
NOT_SETTINGS = ("title", "question", "varies")
# Changing these later (adding a condition or a repetition) must not invalidate runs that already finished.
NOT_PART_OF_SETUP = ("conditions", "reps")


def settings_for(name, overrides):
    s = dict(DEFAULTS)
    s.update({k: v for k, v in PRESETS[name].items() if k not in NOT_SETTINGS})
    s.update({k: v for k, v in overrides.items() if v is not None})
    return argparse.Namespace(**s)


def check_validity(s, thp, c, target_free_mb, free_after_fill_mb, swap_used_before_kb, oom_delta):
    problems = []
    if free_after_fill_mb is not None:
        tol = max(300.0, 0.1 * target_free_mb)
        if abs(free_after_fill_mb - target_free_mb) > tol:
            problems.append("node free memory after the filler was %.0f MB, target %d MB"
                            % (free_after_fill_mb, target_free_mb))
    if swap_used_before_kb != 0:
        problems.append("swap was not empty at the start (%d kB used)" % swap_used_before_kb)
    if oom_delta > 0:
        problems.append("the kernel log shows an out-of-memory event during the run")
    k = s.get("kernel_deltas")
    if not k:
        return problems
    if k.get("pswpout", 0) <= 0:
        problems.append("pswpout did not rise: nothing was swapped out, so there was no pressure")
    huge = k.get("thp_fault_alloc", 0)
    if thp == "always" and huge <= 0:
        problems.append("thp_fault_alloc did not rise although THP is on")
    if thp == "never" and huge > 10:
        problems.append("thp_fault_alloc rose by %g although THP is off" % huge)
    return problems


def run_finished(run_dir):
    """True when this run already has a valid summary, so an interrupted experiment can simply be started again."""
    try:
        with open(os.path.join(run_dir, "summary.json")) as f:
            s = json.load(f)
    except (OSError, ValueError):
        return False
    return "access_mean_per_s" in s and not s.get("validity_problems")


def swap_preparation(c):
    """(keep_ppm, fill_mb) for the swapager helper, or None when swap is left clean."""
    if c.age_ppm < 1000000:
        return c.age_ppm, c.age_fill_mb
    if c.pin_swap_mb > 0:
        return 1000000, c.pin_swap_mb
    return None


def run_one(run_dir, exp, cond, rep, c):
    thp, defrag = CONDITIONS[cond]
    target_free_mb = int(c.size_mb * c.avail_pct / 100) + c.margin_mb

    env.cleanup_leftovers()
    env.reset_swap()
    common.prepare_run(thp, defrag)
    got = common.read_file(common.THP + "/defrag")
    if "[%s]" % defrag not in got:
        sys.exit("THP defrag is '%s' but we asked for '%s'" % (got, defrag))
    swap_used_before_kb = sum(u for _, _, u in env.swap_devices())   # measured BEFORE the swap helper runs
    disk_probe_ms = env.disk_latency_probe(PROBE_SECONDS)            # the device alone, before any memory pressure
    print("    swap device: random 4 KB read takes %s ms (control measurement)"
          % ("%.2f" % disk_probe_ms if disk_probe_ms else "n/a"), flush=True)
    free_before_mb = env.node_free_mb(c.numa_node) or 0
    oom_before = env.oom_count()

    s, problems, filler, ager, free_after_fill_mb = {}, [], None, None, None
    try:
        prep = swap_preparation(c)
        if prep:
            ager, info = env.start_ager(prep[0], prep[1], 1 - c.numa_node)
            used_kb = sum(u for _, _, u in env.swap_devices())
            expected_kb = int(info.get("expected_swap_kb", 0))
            if abs(used_kb - expected_kb) > 0.2 * expected_kb + 65536:
                problems.append("swap in use after preparation was %d kB, expected about %d kB"
                                % (used_kb, expected_kb))
        filler, _ = env.start_filler(target_free_mb, c.numa_node)
        time.sleep(3)
        free_after_fill_mb = env.node_free_mb(c.numa_node)
        cfg = os.path.join(run_dir, "config.txt")
        common.record_config(cfg, dict(vars(c), experiment=exp, condition=cond, thp=thp, defrag=defrag,
                                       repetition=rep, target_free_mb=target_free_mb,
                                       node_free_before_fill_mb="%.0f" % free_before_mb,
                                       node_free_after_fill_mb="%.0f" % (free_after_fill_mb or -1)))
        env.append_config(cfg, env.pressure_state_text(c.numa_node))
        env.append_config(cfg, "swap device: %s, rotational: %s, control read latency: %s ms"
                          % (env.swap_disk_name(), env.swap_disk_is_rotational(), disk_probe_ms))
        extra = ["--pattern", c.pattern, "--hot-pct", str(c.hot_pct), "--window-mb", str(c.window_mb),
                 "--move-mb", str(c.move_mb), "--move-every", str(c.move_every)]
        s = common.run_memhog(run_dir, c.size_mb, c.seconds, numa_node=c.numa_node,
                              sampler_node=1 - c.numa_node, perf_events=None, extra_args=extra,
                              disk=env.swap_disk_name())
        if ager is not None and ager.poll() is not None:
            problems.append("swapager exited during the run, so the prepared swap was released")
    except Exception as e:
        problems.append("run failed: %s" % e)
    finally:
        env.stop_ager(ager)              # first, so the next reset_swap() is quick
        env.stop_filler(filler)
        env.cleanup_leftovers()
        env.wait_for_free(c.numa_node, 0.9 * free_before_mb)

    s.update({"experiment": exp, "condition": cond, "thp": thp, "defrag": defrag, "rep": rep,
              "size_mb": c.size_mb, "avail_pct": c.avail_pct, "pin_swap_mb": c.pin_swap_mb,
              "age_ppm": c.age_ppm, "pattern": c.pattern, "target_free_mb": target_free_mb,
              "node_free_after_fill_mb": free_after_fill_mb, "disk_probe_ms": disk_probe_ms,
              "swap_rotational": env.swap_disk_is_rotational()})
    problems += check_validity(s, thp, c, target_free_mb, free_after_fill_mb,
                               swap_used_before_kb, env.oom_count() - oom_before)
    s["validity_problems"] = problems
    common.save_summary(run_dir, s)
    return s


class Skipped(Exception):
    """This experiment cannot start (bad settings, not enough swap, results made with other settings)."""


def run_experiment(name, a, overrides):
    """Run every condition and repetition of one experiment; runs that already finished are skipped."""
    c = settings_for(name, overrides)
    if c.age_ppm < 1000000 and c.pin_swap_mb > 0:
        raise Skipped("use either aged swap (--age-ppm) or pinned swap (--pin-swap-mb), not both")
    env.setup_swap_environment(c.page_cluster)

    needed_mb = c.size_mb * (100 - c.avail_pct) / 100.0
    have_mb = sum(size for _, size, _ in env.swap_devices()) / 1024.0 - c.pin_swap_mb
    if have_mb < 1.5 * needed_mb and not a.force:
        raise Skipped("usable swap is %.0f MB but about %.0f MB must be swapped out; use --force to run anyway"
                      % (have_mb, needed_mb))

    root = os.path.join(common.HERE, "results", "quick" if a.quick else (a.tag or ""), name)
    os.makedirs(root, exist_ok=True)
    meta_path = os.path.join(root, "experiment.json")
    meta = {"experiment": name, "title": PRESETS[name]["title"], "varies": PRESETS[name]["varies"],
            "question": PRESETS[name]["question"], "settings": vars(c)}
    if os.path.exists(meta_path) and not a.redo:
        with open(meta_path) as f:
            old = json.load(f)
        same = lambda d: {k: v for k, v in d.items() if k not in NOT_PART_OF_SETUP}
        if same(old.get("settings", {})) != same(meta["settings"]):
            raise Skipped("%s already holds results made with different settings. Use the same settings to "
                          "continue, move the folder away, or pass --redo." % root)
    with open(meta_path, "w") as f:
        json.dump(meta, f, indent=2)

    total = c.reps * len(c.conditions)
    print("\n==== %s: %s ====\n%d runs, about %.0f minutes if none is skipped"
          % (name, PRESETS[name]["title"], total, total * (c.seconds + 300) / 60.0), flush=True)
    done = 0
    for rep in range(1, c.reps + 1):
        # Odd repetitions run the conditions in the listed order, even ones in reverse (A B, B A, A B, ...), so a
        # slow drift of the machine or disk cannot favour the condition that always happens to run first.
        for cond in (c.conditions if rep % 2 == 1 else c.conditions[::-1]):
            done += 1
            run_dir = os.path.join(root, cond, "run%d" % rep)
            if not a.redo and run_finished(run_dir):
                print("[%d/%d] %s, %s, repetition %d: already finished, skipping (use --redo to repeat)"
                      % (done, total, name, cond, rep), flush=True)
                continue
            os.makedirs(run_dir, exist_ok=True)
            print("[%d/%d] %s, %s, repetition %d ..." % (done, total, name, cond, rep), flush=True)
            s = run_one(run_dir, name, cond, rep, c)
            k = s.get("kernel_deltas", {})
            num = lambda key: s.get(key) if isinstance(s.get(key), float) else 0
            print("    alloc %.0f s | %.0f accesses/s | resident %.0f MB, swapped %.0f MB | "
                  "huge swap-outs %g, split first %g | %s"
                  % (s.get("alloc_total_s", 0), s.get("access_mean_per_s", 0), num("end_rss_mb"),
                     num("end_swap_mb"), k.get("thp_swpout", 0), k.get("thp_swpout_fallback", 0),
                     "VALID" if not s["validity_problems"] else "PROBLEMS: " + "; ".join(s["validity_problems"])),
                  flush=True)
    print("%s done. results in %s" % (name, root), flush=True)


# swap state -> share of swap slots left scattered (parts per million), see swapager.c
PROBE_CASES = {"clean-swap": 0, "aged-0.5pct": 5000}
PROBE_MB = 1024


def run_probe(a, overrides):
    """What does ONE eviction cost, whole versus split? No memhog, no memory pressure. swapager's probe mode pushes
    1 GB of huge pages and then 1 GB of 4 KB pages out to swap and reports, for each, how many huge pages went whole,
    how many were split first, and how long it took until the data was on disk. Done on clean and on aged swap."""
    c = settings_for("exp3", overrides)
    reps = overrides.get("reps") or 3
    env.setup_swap_environment(c.page_cluster)
    root = os.path.join(common.HERE, "results", "quick" if a.quick else (a.tag or ""), "probe")
    print("\n==== probe: cost of one eviction, whole vs split ====\n%d cases x %d repetitions" % (len(PROBE_CASES), reps),
          flush=True)
    for rep in range(1, reps + 1):
        for case, keep_ppm in (PROBE_CASES.items() if rep % 2 == 1 else reversed(list(PROBE_CASES.items()))):
            run_dir = os.path.join(root, case, "run%d" % rep)
            if os.path.exists(os.path.join(run_dir, "summary.json")):
                print("%s, repetition %d: already finished, skipping" % (case, rep), flush=True)
                continue
            os.makedirs(run_dir, exist_ok=True)
            env.cleanup_leftovers()
            env.reset_swap()
            common.prepare_run("always", "never")           # THP must be on for the huge-page half of the probe
            ager = None
            try:
                ager, info = env.start_ager(keep_ppm, c.age_fill_mb, 1 - c.numa_node, probe_mb=PROBE_MB)
            finally:
                env.stop_ager(ager)
            with open(os.path.join(run_dir, "summary.json"), "w") as f:
                json.dump(dict(info, case=case, rep=rep), f, indent=2)
            print("%s, repetition %d: huge pages whole %s, split first %s, %s s | 4 KB pages: %s s"
                  % (case, rep, info.get("probe_thp_whole"), info.get("probe_thp_split_first"),
                     info.get("probe_thp_pageout_s"), info.get("probe_base_pageout_s")), flush=True)
    print_probe_summary(root)


def print_probe_summary(root):
    """Median over repetitions, per case; also saved as probe_summary.csv next to the runs."""
    import statistics
    keys = ["probe_thp_whole", "probe_thp_split_first", "probe_thp_pageout_s", "probe_base_pageout_s"]
    rows = []
    for case in PROBE_CASES:
        runs = []
        for path in sorted(os.listdir(os.path.join(root, case))) if os.path.isdir(os.path.join(root, case)) else []:
            try:
                with open(os.path.join(root, case, path, "summary.json")) as f:
                    runs.append(json.load(f))
            except (OSError, ValueError):
                pass
        med = {k: statistics.median(float(r[k]) for r in runs if k in r) for k in keys if any(k in r for r in runs)}
        if med:
            rows.append(dict(med, case=case, n=len(runs)))
    print("\nprobe summary (medians; %d MB of each kind pushed to swap)" % PROBE_MB)
    for r in rows:
        print("  %-12s n=%d  huge pages: whole %.0f, split first %.0f, %.1f s | 4 KB pages: %.1f s"
              % (r["case"], r["n"], r.get("probe_thp_whole", 0), r.get("probe_thp_split_first", 0),
                 r.get("probe_thp_pageout_s", 0), r.get("probe_base_pageout_s", 0)))
    with open(os.path.join(root, "probe_summary.csv"), "w") as f:
        f.write("case,n," + ",".join(keys) + "\n")
        for r in rows:
            f.write("%s,%d," % (r["case"], r["n"]) + ",".join(str(r.get(k, "")) for k in keys) + "\n")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("experiments", nargs="+", choices=list(PRESETS) + ["list", "probe"],
                    help="one or more experiment names; they run one after another in the order given")
    ap.add_argument("--quick", action="store_true", help="1 GB array, 60 s, 1 repetition (harness test)")
    ap.add_argument("--force", action="store_true", help="skip the swap-size check")
    ap.add_argument("--redo", action="store_true",
                    help="run everything again, even runs that already finished with these settings")
    for name, typ in (("size_mb", int), ("avail_pct", int), ("margin_mb", int), ("seconds", int), ("reps", int),
                      ("numa_node", int), ("page_cluster", int), ("pin_swap_mb", int), ("age_ppm", int),
                      ("age_fill_mb", int), ("hot_pct", int), ("window_mb", int), ("move_mb", int),
                      ("move_every", int)):
        ap.add_argument("--" + name.replace("_", "-"), dest=name, type=typ, default=None)
    ap.add_argument("--pattern", default=None,
                    choices=["random", "sequential", "hot-contig", "hot-scatter", "moving-hot"])
    ap.add_argument("--conditions", nargs="+", default=None, choices=list(CONDITIONS))
    ap.add_argument("--tag", default=None,
                    help="keep results in results/<tag>/<exp>/ (a new batch, another swap device, ...) so they "
                         "never mix with or get skipped because of earlier results")
    a = ap.parse_args()

    if "list" in a.experiments:
        for n in PRESETS:
            c = settings_for(n, {})
            runs = c.reps * len(c.conditions)
            print("%s: %s\n    differs from exp3: %s\n    question: %s\n"
                  "    %d runs x (%d s + about 300 s of setup) = about %.1f hours"
                  % (n, PRESETS[n]["title"], PRESETS[n]["varies"], PRESETS[n]["question"], runs, c.seconds,
                     runs * (c.seconds + 300) / 3600.0))
        return
    overrides = {k: v for k, v in vars(a).items() if k not in ("experiments", "quick", "force", "redo", "tag")}
    if a.quick:
        overrides.update(size_mb=1024, seconds=60, reps=1)
    experiments = list(dict.fromkeys(a.experiments))          # same experiment named twice runs once

    common.require_root()
    common.setup_environment()

    hours = 0.0
    for n in experiments:
        if n == "probe":
            continue
        c = settings_for(n, overrides)
        hours += c.reps * len(c.conditions) * (c.seconds + 300) / 3600.0
    print("queue: %s (about %.1f hours if no run is skipped)" %(" -> ".join(experiments), hours), flush=True)

    outcome = {}
    for n in experiments:
        try:
            if n == "probe":
                run_probe(a, overrides)
            else:
                run_experiment(n, a, overrides)
            outcome[n] = "finished"
        except Skipped as e:                  # one experiment's problem must not stop the rest of the queue
            print("\n==== %s NOT RUN: %s ====" % (n, e), flush=True)
            outcome[n] = "not run"
        except Exception as e:
            print("\n==== %s STOPPED BY AN ERROR: %s ====" % (n, e), flush=True)
            outcome[n] = "error"
    print("\nqueue summary:", ", ".join("%s: %s" % kv for kv in outcome.items()), flush=True)
    print("runs with validity problems are listed by analyze_pressure.py as excluded", flush=True)


if __name__ == "__main__":
    main()