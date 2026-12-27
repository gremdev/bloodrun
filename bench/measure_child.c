// Tiny launch wrapper for budget measurements.
//
// A Python parent has a ~16 MB RSS, and Linux's ru_maxrss is inherited across
// fork/exec, so measuring the app directly from Python would always report at
// least Python's own peak RSS. This wrapper is a < 2 MB process that fork/execs
// the app with stdin/stdout/stderr still attached to the caller's PTY and writes
// the child's wait4 rusage to a path given on the command line:
//
//   measure_child APP_BIN STATS_PATH [ARGS...]
//
// STATS_PATH is a sibling temporary file prepared by the harness. The wrapper
// writes "<exit> <ru_maxrss_bytes> <cpu_ms>\n" there and exits with the child's
// status. On fork/exec failure it writes "error\n" and exits 2.
// ru_maxrss is bytes on Darwin and KiB on Linux; Linux is converted to bytes.

#define _GNU_SOURCE
#include <errno.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/resource.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <unistd.h>

int main(int argc, char **argv) {
    if (argc < 3) {
        fprintf(stderr, "usage: measure_child APP_BIN STATS_PATH [ARGS...]\n");
        return 2;
    }
    const char *app = argv[1];
    const char *stats_path = argv[2];
    char *child_args[argc - 1];
    child_args[0] = argv[1];
    for (int i = 3; i < argc; i++) {
        child_args[i - 2] = argv[i];
    }
    child_args[argc - 2] = NULL;
    pid_t pid = fork();
    if (pid < 0) {
        fprintf(stderr, "measure_child: fork: %s\n", strerror(errno));
        return 2;
    }
    if (pid == 0) {
        execv(app, child_args);
        fprintf(stderr, "measure_child: execv %s: %s\n", app, strerror(errno));
        _exit(127);
    }
    int status = 0;
    struct rusage usage;
    if (wait4(pid, &status, 0, &usage) < 0) {
        fprintf(stderr, "measure_child: wait4: %s\n", strerror(errno));
        return 2;
    }
#if defined(__linux__)
    /* Linux ru_maxrss is in KiB. */
    unsigned long long rss = (unsigned long long)usage.ru_maxrss * 1024ULL;
#else
    /* Darwin ru_maxrss is already in bytes. */
    unsigned long long rss = (unsigned long long)usage.ru_maxrss;
#endif
    double cpu_ms = (usage.ru_utime.tv_sec + usage.ru_stime.tv_sec) * 1000.0 +
                    (usage.ru_utime.tv_usec + usage.ru_stime.tv_usec) / 1000.0;
    int exit_code = WIFEXITED(status) ? WEXITSTATUS(status) : 1;
    FILE *stats = fopen(stats_path, "w");
    if (!stats) {
        fprintf(stderr, "measure_child: fopen %s: %s\n", stats_path, strerror(errno));
        return 2;
    }
    fprintf(stats, "%d %llu %.3f\n", exit_code, rss, cpu_ms);
    fclose(stats);
    return exit_code;
}
