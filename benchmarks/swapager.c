/* swapager.c - "ages" the swap area. It pushes --fill-mb of 4 KB pages out to swap, then frees all but a
 * random --keep-ppm parts-per-million of them, so the survivors pin single slots scattered over the
 * whole swap area. It then sleeps, holding those slots, until it is killed.
 * Run: numactl --membind=1 ./swapager --fill-mb 7900 --keep-ppm 2000 [--probe-mb 1024] [--seed 1] */
#define _GNU_SOURCE
#include <getopt.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <time.h>
#include <unistd.h>

#ifndef MADV_PAGEOUT
#define MADV_PAGEOUT 21
#endif
#define PAGE 4096UL
#define HUGE (2UL << 20)

static double now_sec(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return ts.tv_sec + ts.tv_nsec / 1e9;
}

static uint64_t rng_next(uint64_t *s) {
    uint64_t x = *s;
    x ^= x >> 12; x ^= x << 25; x ^= x >> 27;
    *s = x;
    return x * 0x2545F4914F6CDD1DULL;
}

static long swap_used_kb(void) {
    FILE *f = fopen("/proc/swaps", "r");
    if (!f) return -1;
    char line[512];
    long used = 0;
    if (!fgets(line, sizeof line, f)) { fclose(f); return -1; }      /* header */
    while (fgets(line, sizeof line, f)) {
        char name[256], type[32];
        long size, u;
        if (sscanf(line, "%255s %31s %ld %ld", name, type, &size, &u) == 4) used += u;
    }
    fclose(f);
    return used;
}

static long writeback_kb(void) {
    FILE *f = fopen("/proc/meminfo", "r");
    if (!f) return 0;
    char line[256];
    long kb = 0;
    while (fgets(line, sizeof line, f))
        if (sscanf(line, "Writeback: %ld kB", &kb) == 1) break;
    fclose(f);
    return kb;
}

/* MADV_PAGEOUT starts the disk writes but may return before they finish. */
static void wait_writeback(void) {
    double deadline = now_sec() + 900;
    while (writeback_kb() > 4096 && now_sec() < deadline) usleep(50000);
}

static void thp_swpout_counters(long *whole, long *fallback) {
    *whole = *fallback = -1;
    FILE *f = fopen("/proc/vmstat", "r");
    if (!f) return;
    char key[64];
    long v;
    while (fscanf(f, "%63s %ld", key, &v) == 2) {
        if (!strcmp(key, "thp_swpout")) *whole = v;
        else if (!strcmp(key, "thp_swpout_fallback")) *fallback = v;
    }
    fclose(f);
}

static void free_run(uint8_t *buf, size_t *start, size_t *len) {
    if (*len) { madvise(buf + *start * PAGE, *len * PAGE, MADV_DONTNEED); *len = 0; }
}

/* Swap out `mb` MB (huge pages or 4 KB pages) and report how it went. Needs THP enabled for huge=1. */
static void probe(size_t mb, int huge) {
    const char *tag = huge ? "thp" : "base";
    size_t plen = mb << 20;
    uint8_t *raw = mmap(NULL, plen + HUGE, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (raw == MAP_FAILED) { perror("mmap probe"); return; }
    uint8_t *pb = (uint8_t *)(((uintptr_t)raw + HUGE - 1) & ~(HUGE - 1));
    madvise(pb, plen, huge ? MADV_HUGEPAGE : MADV_NOHUGEPAGE);
    for (size_t off = 0; off < plen; off += PAGE) pb[off] = 1;
    long w0, f0, w1, f1;
    thp_swpout_counters(&w0, &f0);
    double t0 = now_sec();
    madvise(pb, plen, MADV_PAGEOUT);
    wait_writeback();
    double dt = now_sec() - t0;
    thp_swpout_counters(&w1, &f1);
    printf("probe_%s_mb=%zu\nprobe_%s_whole=%ld\nprobe_%s_split_first=%ld\nprobe_%s_pageout_s=%.3f\n",
           tag, mb, tag, w1 - w0, tag, f1 - f0, tag, dt);
    munmap(raw, plen + HUGE);                    /* releases the probe's swap slots again */
    wait_writeback();
}

int main(int argc, char **argv) {
    setvbuf(stdout, NULL, _IOLBF, 0);
    long fill_mb = 0, keep_ppm = 0, probe_mb = 0;
    uint64_t seed = 1;
    static struct option opts[] = {
        {"fill-mb", required_argument, 0, 'f'}, {"keep-ppm", required_argument, 0, 'k'},
        {"probe-mb", required_argument, 0, 'p'}, {"seed", required_argument, 0, 's'}, {0, 0, 0, 0}};
    int o;
    while ((o = getopt_long(argc, argv, "", opts, NULL)) != -1) {
        if (o == 'f') fill_mb = atol(optarg);
        else if (o == 'k') keep_ppm = atol(optarg);
        else if (o == 'p') probe_mb = atol(optarg);
        else if (o == 's') seed = strtoull(optarg, NULL, 10);
        else return 2;
    }
    if (fill_mb < 64 || keep_ppm < 0 || keep_ppm > 1000000) {
        fprintf(stderr, "need --fill-mb >= 64 and 0 <= --keep-ppm <= 1000000\n");
        return 2;
    }
    FILE *adj = fopen("/proc/self/oom_score_adj", "w");   /* if memory runs out, die first */
    if (adj) { fputs("1000", adj); fclose(adj); }

    size_t len = (size_t)fill_mb << 20, npages = len / PAGE;
    uint8_t *buf = mmap(NULL, len, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (buf == MAP_FAILED) { perror("mmap"); return 1; }
    madvise(buf, len, MADV_NOHUGEPAGE);                    /* always 4 KB pages, whatever the THP setting */
    for (size_t i = 0; i < npages; i++) buf[i * PAGE] = (uint8_t)(i | 1);

    /* 1. Push everything to swap, in 256 MB pieces so progress is visible. */
    const size_t CH = 256UL << 20;
    for (size_t off = 0; off < len; off += CH) {
        size_t n = (len - off < CH) ? len - off : CH;
        if (madvise(buf + off, n, MADV_PAGEOUT) != 0) { perror("madvise(MADV_PAGEOUT)"); return 1; }
        printf("progress paged_out_mb=%zu swap_used_kb=%ld\n", (off + n) >> 20, swap_used_kb());
    }
    wait_writeback();

    /* 2. Free every page except a random keep_ppm/1e6 share; freeing a page releases its swap slot. */
    uint64_t rng = seed ? seed : 1;
    uint64_t thresh = ((uint64_t)keep_ppm << 32) / 1000000ULL;
    size_t kept = 0, run_start = 0, run_len = 0;
    for (size_t i = 0; i < npages; i++) {
        uint32_t r = (uint32_t)(rng_next(&rng) >> 32);
        if (r < thresh) { kept++; free_run(buf, &run_start, &run_len); }
        else { if (!run_len) run_start = i; run_len++; }
    }
    free_run(buf, &run_start, &run_len);
    wait_writeback();
    sleep(1);

    printf("fill_mb=%ld\nkeep_ppm=%ld\nkept_pages=%zu\nexpected_swap_kb=%zu\nswap_used_kb=%ld\n",
           fill_mb, keep_ppm, kept, kept * (PAGE / 1024), swap_used_kb());

    if (probe_mb > 0) { probe((size_t)probe_mb, 1); probe((size_t)probe_mb, 0); }

    printf("READY\n");
    for (;;) pause();
}