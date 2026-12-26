#!/usr/bin/env python3
"""
analyze_pressure.py -- tables and plots for one or more pressure experiments (results/<exp>/).

  python3 analyze_pressure.py exp4              # tables + plots for exp4, saved in results/exp4/analysis/
  python3 analyze_pressure.py exp3 exp4 exp5    # the same for each, then a side-by-side table of key numbers
                                                # and the THP-on / THP-off ratios of each experiment

Every experiment is analysed from its own folder only, so a new experiment (say exp6) can be added later and
compared with exp3 to exp5 without running any of them again. The cross-experiment output is a table of medians
and ratios, not a statistical test or a combined plot.

Beyond the plain totals it separates the ALLOCATION step from the ACCESS step (when did the huge-page splits
happen?) and finds the moment of the first splits (what did throughput do before and after?).
"""
import argparse
import csv
import glob
import json
import os
import statistics

HERE = os.path.dirname(os.path.abspath(__file__))
RESULTS = os.path.join(HERE, "results")

CONDITIONS = ["thp-off", "defrag-never", "defrag-defer", "defrag-always"]
LABELS = {"thp-off": "THP off", "defrag-never": "THP on, defrag never",
          "defrag-defer": "THP on, defrag defer", "defrag-always": "THP on, defrag always"}
COLORS = {"thp-off": "tab:gray", "defrag-never": "tab:green",
          "defrag-defer": "tab:orange", "defrag-always": "tab:red"}

FIRST_SPLIT_MIN = 10      # "splitting has started" = this many cumulative splits (one stray split is not a trend)
BEFORE_AFTER_S = 300      # seconds of throughput averaged before / after that moment
# A run can be in one of two very different states: waiting for the disk (hundreds to thousands of accesses/s) or
# running entirely from RAM (millions/s). Above MEMORY_SPEED accesses/s the program is certainly not waiting for swap.
MEMORY_SPEED = 1000000
COLLAPSE_S = 30           # "collapsed" = this many seconds in a row below a tenth of MEMORY_SPEED after having reached it

# Values memhog prints itself; derived values are computed below; every other metric is a kernel counter change.
FROM_PROGRAM = {"alloc_total_s", "access_mean_per_s", "access_majflt", "access_sys_s",
                "after_alloc_rss_mb", "after_alloc_swap_mb", "end_rss_mb", "end_swap_mb",
                "after_alloc_anon_huge_mb", "end_anon_huge_mb", "disk_probe_ms"}
DERIVED = {"fallback_fraction", "acc_first", "acc_last", "acc_trend", "refault_ratio",
           "alloc_swpout", "alloc_split", "access_swpout", "access_split",
           "first_split_s", "acc_before_split", "acc_after_split",
           "acc_median", "memory_speed_frac", "memory_speed_start_s", "collapse_s",
           "ms_per_fault", "sys_us_per_fault", "disk_read_ms_per_io", "disk_write_ms_per_io", "disk_write_mb"}

# (key, label, shown in the printed table?)  -- everything is written to the CSV regardless.
METRICS = [
    ("alloc_total_s", "allocation time (s)", True),
    ("access_mean_per_s", "accesses per second, whole access step", True),
    ("acc_median", "accesses per second, MEDIAN second of the access step", True),
    ("memory_speed_frac", "share of seconds running at memory speed (> %d/s)" % MEMORY_SPEED, True),
    ("memory_speed_start_s", "seconds until memory speed was first reached", True),
    ("collapse_s", "seconds at which memory speed was lost again (-: never)", True),
    ("ms_per_fault", "time per major fault (ms; only meaningful when swap-bound)", True),
    ("sys_us_per_fault", "program's system CPU per major fault (us)", True),
    ("disk_probe_ms", "control: random 4 KB read of the idle swap device (ms)", True),
    ("disk_read_ms_per_io", "swap device: average time per read during the run (ms)", True),
    ("disk_write_ms_per_io", "swap device: average time per write during the run (ms)", True),
    ("disk_write_mb", "data written to the swap device (MB)", False),
    ("acc_first", "accesses per second, first window", True),
    ("acc_last", "accesses per second, last window", True),
    ("acc_trend", "last window / first window", False),
    ("access_majflt", "program's major faults (swap-ins it waited for)", False),
    ("access_sys_s", "program's system CPU in access step (s)", False),
    ("after_alloc_rss_mb", "resident memory after allocation (MB)", True),
    ("after_alloc_swap_mb", "swapped-out memory after allocation (MB)", True),
    ("end_rss_mb", "resident memory at the end (MB)", False),
    ("end_swap_mb", "swapped-out memory at the end (MB)", True),
    ("after_alloc_anon_huge_mb", "memory in huge pages after allocation (MB)", True),
    ("end_anon_huge_mb", "memory in huge pages at the end (MB)", True),
    ("thp_fault_alloc", "huge pages obtained at fault time", False),
    ("thp_fault_fallback", "huge-page attempts that fell back to 4 KB", True),
    ("thp_swpout", "huge pages swapped out whole (total)", True),
    ("thp_swpout_fallback", "huge pages split before swap-out (total)", True),
    ("fallback_fraction", "share of huge-page evictions split first (total)", True),
    ("alloc_swpout", "  during allocation: swapped out whole", True),
    ("alloc_split", "  during allocation: split first", True),
    ("access_swpout", "  during access: swapped out whole", True),
    ("access_split", "  during access: split first", True),
    ("first_split_s", "seconds from start until splitting began", True),
    ("acc_before_split", "accesses/s in the %d s before that" % BEFORE_AFTER_S, True),
    ("acc_after_split", "accesses/s in the %d s after that" % BEFORE_AFTER_S, True),
    ("thp_split_page", "huge pages split (any reason)", False),
    ("thp_split_page_failed", "split attempts that failed", False),
    ("thp_collapse_alloc", "huge pages rebuilt by khugepaged", False),
    ("pswpout", "4 KB pages written to swap", True),
    ("pswpin", "4 KB pages read from swap", True),
    ("refault_ratio", "swap-ins per swap-out (pswpin / pswpout)", True),
    ("pgmajfault", "major page faults (whole system)", False),
    ("pgscan_kswapd", "pages examined by kswapd", False),
    ("pgsteal_kswapd", "pages freed by kswapd", False),
    ("pgscan_direct", "pages examined by the program's own reclaim", True),
    ("pgsteal_direct", "pages freed by the program's own reclaim", False),
    ("allocstall", "allocation stalls (direct reclaim)", True),
    ("compact_stall", "direct compaction attempts", False),
    ("cpu_kswapd0_s", "kswapd CPU time (s)", True),
    ("cpu_kcompactd0_s", "kcompactd CPU time (s)", False),
    ("cpu_khugepaged_s", "khugepaged CPU time (s)", False),
]
METRIC_KEYS = [m[0] for m in METRICS]
LABEL = {m[0]: m[1] for m in METRICS}

# Columns of the side-by-side comparison across experiments.
COMPARE_KEYS = ["alloc_total_s", "access_mean_per_s", "acc_median", "ms_per_fault", "disk_probe_ms", "collapse_s", "thp_swpout", "thp_swpout_fallback", "fallback_fraction",
                "alloc_split", "access_split", "first_split_s", "pswpin", "pswpout", "refault_ratio",
                "allocstall", "pgscan_direct", "cpu_kswapd0_s"]

# (title, kind, counters.csv column)
PANELS = [
    ("share of huge-page evictions split first (cumulative)", "frac", None),
    ("huge pages swapped out whole (per s)", "rate", "thp_swpout"),
    ("huge pages split before swap-out (per s)", "rate", "thp_swpout_fallback"),
    ("huge pages split, any reason (per s)", "rate", "thp_split_page"),
    ("4 KB pages written to swap (per s)", "rate", "pswpout"),
    ("4 KB pages read from swap (per s)", "rate", "pswpin"),
    ("major page faults (per s)", "rate", "pgmajfault"),
    ("swap in use (MB)", "swapused", None),
    ("memory in huge pages (MB)", "level_mb", "mem_AnonHugePages_kB"),
    ("kswapd CPU (fraction of one core)", "rate", "cpu_kswapd0_s"),
    ("allocation stalls (per s)", "rate", "allocstall"),
    ("node 0 free memory (MB)", "level_mb", "mem_Node0MemFree_kB"),
]


def num(x):
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def read_rows(path):
    try:
        with open(path) as f:
            return list(csv.DictReader(f))
    except OSError:
        return []


def smooth(vals, w):
    """Moving average over the last w values."""
    out, window, total = [], [], 0.0
    for v in vals:
        window.append(v)
        total += v
        if len(window) > w:
            total -= window.pop(0)
        out.append(total / len(window))
    return out


def mean_or_none(vals):
    return statistics.mean(vals) if vals else None


def split_phases(rows, t0, alloc_end_t):
    """Whole and split huge-page evictions during allocation and during access, and when splitting began."""
    t = [float(r["epoch"]) - t0 for r in rows]
    sw = [num(r.get("thp_swpout")) for r in rows]
    fb = [num(r.get("thp_swpout_fallback")) for r in rows]
    if None in sw or None in fb or len(rows) < 3:
        return {}
    cut = next((i for i, x in enumerate(t) if x >= alloc_end_t), len(t) - 1) if alloc_end_t is not None else 0
    first = next((ti for ti, f in zip(t, fb) if f - fb[0] >= FIRST_SPLIT_MIN), None)
    return {"alloc_swpout": sw[cut] - sw[0], "alloc_split": fb[cut] - fb[0],
            "access_swpout": sw[-1] - sw[cut], "access_split": fb[-1] - fb[cut], "first_split_s": first}


def load_runs(root):
    runs = []
    for path in sorted(glob.glob(os.path.join(root, "*", "run*", "summary.json"))):
        run_dir = os.path.dirname(path)
        with open(path) as f:
            s = json.load(f)
        if "condition" not in s:
            continue
        k = s.get("kernel_deltas", {})
        rec = {"dir": run_dir, "exp": s.get("experiment", os.path.basename(root)), "cond": s["condition"],
               "rep": s["rep"], "valid": not s.get("validity_problems") and "access_mean_per_s" in s,
               "problems": s.get("validity_problems", []), "window_s": None,
               "t0": s.get("alloc_start_epoch"), "alloc_end_t": None}
        if rec["t0"] is not None and s.get("alloc_end_epoch") is not None:
            rec["alloc_end_t"] = s["alloc_end_epoch"] - rec["t0"]
        for key in METRIC_KEYS:
            rec[key] = None if key in DERIVED else (s.get(key) if key in FROM_PROGRAM else k.get(key))
        sw, fb = k.get("thp_swpout"), k.get("thp_swpout_fallback")
        rec["fallback_fraction"] = fb / (sw + fb) if sw is not None and fb is not None and sw + fb > 0 else None
        if k.get("pswpout"):
            rec["refault_ratio"] = k.get("pswpin", 0) / k["pswpout"]

        elapsed, faults = s.get("access_elapsed_s"), s.get("access_majflt")
        if isinstance(elapsed, float) and faults:
            rec["ms_per_fault"] = 1000.0 * elapsed / faults
            if isinstance(s.get("access_sys_s"), float):
                rec["sys_us_per_fault"] = 1e6 * s["access_sys_s"] / faults
        if k.get("disk_reads"):
            rec["disk_read_ms_per_io"] = k.get("disk_read_ms", 0) / k["disk_reads"]
        if k.get("disk_writes"):
            rec["disk_write_ms_per_io"] = k.get("disk_write_ms", 0) / k["disk_writes"]
            rec["disk_write_mb"] = k.get("disk_write_sectors", 0) * 512 / 1048576.0

        series = []        # (seconds since start, accesses per second)
        for r in read_rows(os.path.join(run_dir, "memhog.csv")):
            v = num(r.get("acc_per_s"))
            if v is not None and rec["t0"] is not None:
                series.append((float(r["epoch"]) - rec["t0"], v))
        vals = [v for _, v in series]
        if vals:
            rec["acc_median"] = statistics.median(vals)
            rec["memory_speed_frac"] = sum(v > MEMORY_SPEED for v in vals) / len(vals)
            rec["memory_speed_start_s"] = next((t for t, v in series if v > MEMORY_SPEED), None)
            rec["collapse_s"] = find_collapse(series)
        if len(vals) >= 20:
            w = max(10, min(120, len(vals) // 4))
            rec["window_s"] = w
            rec["acc_first"], rec["acc_last"] = statistics.mean(vals[:w]), statistics.mean(vals[-w:])
            rec["acc_trend"] = rec["acc_last"] / rec["acc_first"] if rec["acc_first"] else None

        if rec["t0"] is not None:
            rec.update(split_phases(read_rows(os.path.join(run_dir, "counters.csv")), rec["t0"], rec["alloc_end_t"]))
            first = rec.get("first_split_s")
            if first is not None:
                start = rec["alloc_end_t"] or 0
                rec["acc_before_split"] = mean_or_none([v for t, v in series if max(start, first - BEFORE_AFTER_S) <= t < first])
                rec["acc_after_split"] = mean_or_none([v for t, v in series if first <= t < first + BEFORE_AFTER_S])
        runs.append(rec)
    return runs


def find_collapse(series):
    """Second at which a run that had reached memory speed fell back to disk speed for COLLAPSE_S seconds in a row,
    or None if that never happened."""
    reached, low = False, 0
    for i, (_, v) in enumerate(series):
        if v > MEMORY_SPEED:
            reached, low = True, 0
        elif reached and v < MEMORY_SPEED / 10:
            low += 1
            if low == COLLAPSE_S:
                return series[i - COLLAPSE_S + 1][0]
        else:
            low = 0
    return None


def median_range(values):
    vals = [v for v in values if isinstance(v, (int, float))]
    return (statistics.median(vals), min(vals), max(vals)) if vals else None


def summarize(runs):
    groups = {}
    for r in runs:
        if r["valid"]:
            groups.setdefault(r["cond"], []).append(r)
    return {c: dict({"n": len(rs)}, **{m: median_range([r.get(m) for r in rs]) for m in METRIC_KEYS})
            for c, rs in groups.items()}


def print_and_save(exp, runs, summary, outdir):
    bad = [r for r in runs if not r["valid"]]
    print("\n##### %s: runs found %d, excluded as invalid %d" % (exp, len(runs), len(bad)))
    for r in bad:
        print("  excluded:", r["dir"], "|", "; ".join(r["problems"]) or "no access data")
    conds = [c for c in CONDITIONS if c in summary]
    if not conds:
        return
    window = next((r["window_s"] for r in runs if r["window_s"]), "?")
    print("=== %s (medians over valid repetitions; first/last window = %s s) ===" % (exp, window))
    print("%-52s" % "" + "".join(" %22s" % LABELS[c] for c in conds))
    print("%-52s" % "valid runs" + "".join(" %22d" % summary[c]["n"] for c in conds))
    with open(os.path.join(outdir, "summary_conditions.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["experiment", "condition", "metric", "median", "min", "max", "n_runs"])
        for key, label, shown in METRICS:
            cells = []
            for c in conds:
                m = summary[c][key]
                cells.append("%22s" % ("-" if m is None else "%.4g" % m[0]))
                if m is not None:
                    w.writerow([exp, c, key, m[0], m[1], m[2], summary[c]["n"]])
            if shown:
                print("%-52s %s" % (label, " ".join(cells)))
    base = summary.get("thp-off")
    if base:
        print("\nspeed relative to THP off (above 1 = faster than THP off):")
        for c in conds:
            for key, name in (("acc_median", "median second"), ("access_mean_per_s", "whole step")):
                a, b = summary[c][key], base[key]
                if c != "thp-off" and a and b and b[0]:
                    print("  %-24s %-12s %.2fx" % (LABELS[c], name, a[0] / b[0]))


def print_comparison(exps, all_summaries, path):
    cols = [(e, c) for e in exps for c in ("thp-off", "defrag-never") if c in all_summaries.get(e, {})]
    print("\n##### side-by-side (medians)")
    print("%-22s" % "metric" + "".join("%24s" % ("%s | %s" % (e, c)) for e, c in cols))
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["metric"] + ["%s | %s" % ec for ec in cols])
        for key in COMPARE_KEYS:
            cells = [(all_summaries[e][c][key][0] if all_summaries[e][c][key] else None) for e, c in cols]
            print("%-22s" % key + "".join("%24s" % ("-" if v is None else "%.4g" % v) for v in cells))
            w.writerow([key] + ["" if v is None else v for v in cells])
    print("saved", path)
    print("\n##### THP on (defrag never) divided by THP off, per experiment")
    ratio_keys = ["alloc_total_s", "access_mean_per_s", "acc_median", "ms_per_fault", "disk_read_ms_per_io", "pswpin", "pswpout", "allocstall", "cpu_kswapd0_s"]
    print("%-22s" % "metric" + "".join("%12s" % e for e in exps))
    for key in ratio_keys:
        cells = []
        for e in exps:
            on, off = all_summaries[e].get("defrag-never"), all_summaries[e].get("thp-off")
            a, b = (on[key] if on else None), (off[key] if off else None)
            cells.append("%12s" % ("-" if not a or not b or not b[0] else "%.2fx" % (a[0] / b[0])))
        print("%-22s" % key + "".join(cells))


def get_plt():
    try:
        import matplotlib
        matplotlib.use("Agg")
        import matplotlib.pyplot as plt
        return plt
    except ImportError:
        print("matplotlib is not installed, so plots were skipped (sudo apt install python3-matplotlib)")
        return None


def plot_throughput(plt, exp, runs, outdir):
    fig, ax = plt.subplots(figsize=(9, 5))
    handles = {}
    for r in runs:
        rows = read_rows(os.path.join(r["dir"], "memhog.csv"))
        if not rows or r["t0"] is None:
            continue
        t = [float(x["epoch"]) - r["t0"] for x in rows]
        y = smooth([float(x["acc_per_s"]) for x in rows], 10)
        (line,) = ax.plot(t, y, color=COLORS[r["cond"]], alpha=0.8)
        handles.setdefault(r["cond"], line)
        if r.get("first_split_s") is not None:
            ax.axvline(r["first_split_s"], color=COLORS[r["cond"]], ls="--", alpha=0.6)
    ax.set_xlabel("seconds since memhog started allocating (dashed: splitting began)")
    ax.set_ylabel("accesses per second (10 s average)")
    ax.set_title("%s: throughput" % exp)
    ax.set_ylim(bottom=0)
    ax.legend([handles[c] for c in CONDITIONS if c in handles], [LABELS[c] for c in CONDITIONS if c in handles])
    fig.savefig(os.path.join(outdir, "throughput.png"), dpi=150, bbox_inches="tight")
    plt.close(fig)


def panel_xy(rows, t, kind, key):
    """x and y values of one panel for one run."""
    if kind == "frac":
        sw0, fb0 = num(rows[0].get("thp_swpout")), num(rows[0].get("thp_swpout_fallback"))
        xs, ys = [], []
        for ti, r in zip(t, rows):
            sw, fb = num(r.get("thp_swpout")), num(r.get("thp_swpout_fallback"))
            if None in (sw, fb, sw0, fb0):
                continue
            total = (sw - sw0) + (fb - fb0)
            if total > 0:
                xs.append(ti)
                ys.append((fb - fb0) / total)
        return xs, ys
    if kind == "swapused":
        f0 = num(rows[0].get("mem_SwapFree_kB"))
        pairs = [(ti, num(r.get("mem_SwapFree_kB"))) for ti, r in zip(t, rows)]
        pairs = [(ti, (f0 - v) / 1024.0) for ti, v in pairs if v is not None and f0 is not None]
        return [p[0] for p in pairs], [p[1] for p in pairs]
    vals = [num(r.get(key)) for r in rows]
    if None in vals:
        return [], []
    if kind == "level_mb":
        return t, [v / 1024.0 for v in vals]
    xs, ys = [], []                                   # kind == "rate"
    for i in range(1, len(vals)):
        dt = t[i] - t[i - 1]
        if dt > 0:
            xs.append(t[i])
            ys.append((vals[i] - vals[i - 1]) / dt)
    return xs, smooth(ys, 10)


def plot_counters(plt, exp, runs, outdir):
    fig, axes = plt.subplots(4, 3, figsize=(16, 15))
    handles = {}
    for r in runs:
        rows = read_rows(os.path.join(r["dir"], "counters.csv"))
        if len(rows) < 3 or r["t0"] is None:
            continue
        t = [float(x["epoch"]) - r["t0"] for x in rows]
        for ax, (title, kind, key) in zip(axes.flat, PANELS):
            xs, ys = panel_xy(rows, t, kind, key)
            if not xs:
                continue
            (line,) = ax.plot(xs, ys, color=COLORS[r["cond"]], alpha=0.8)
            handles.setdefault(r["cond"], line)
            if r["alloc_end_t"] is not None:
                ax.axvline(r["alloc_end_t"], color=COLORS[r["cond"]], ls=":", alpha=0.4)
    for ax, (title, _, _) in zip(axes.flat, PANELS):
        ax.set_title(title, fontsize=10)
        ax.set_xlabel("seconds since memhog started allocating", fontsize=8)
    fig.legend([handles[c] for c in CONDITIONS if c in handles], [LABELS[c] for c in CONDITIONS if c in handles],
               loc="lower center", ncol=4)
    fig.suptitle("%s (dotted lines: end of the allocation step)" % exp)
    fig.tight_layout(rect=(0, 0.04, 1, 0.97))
    fig.savefig(os.path.join(outdir, "counters.png"), dpi=130, bbox_inches="tight")
    plt.close(fig)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("experiments", nargs="+", help="experiment names, e.g. exp3 exp4")
    ap.add_argument("--results", default=RESULTS, help="folder that holds the experiment folders")
    ap.add_argument("--no-plots", action="store_true")
    a = ap.parse_args()

    plt = None if a.no_plots else get_plt()
    all_summaries = {}
    for exp in a.experiments:
        root = os.path.join(a.results, exp)
        runs = load_runs(root)
        if not runs:
            print("no summary.json files found under", root)
            continue
        outdir = os.path.join(root, "analysis")
        os.makedirs(outdir, exist_ok=True)
        all_summaries[exp] = summarize(runs)
        print_and_save(exp, runs, all_summaries[exp], outdir)
        valid = [r for r in runs if r["valid"]]
        if plt and valid:
            plot_throughput(plt, exp, valid, outdir)
            plot_counters(plt, exp, valid, outdir)
        print("saved to", outdir)
    if len(all_summaries) > 1:
        names = list(all_summaries)
        print_comparison(names, all_summaries, os.path.join(a.results, "compare_" + "_".join(names) + ".csv"))


if __name__ == "__main__":
    main()