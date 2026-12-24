/*
 * kwin-virtual-output: hold a KWin virtual display open while no real display is connected, so Sunshine can still
 * stream the desktop (KWin keeps the session alive on the virtual output). Used by sunshine-headless.
 *
 * It watches the compositor's wl_output globals. When the last real output goes away it asks KWin for a virtual
 * output named "Virtual-sunshine" through KDE's zkde_screencast_unstable_v1 protocol (stream_virtual_output, v2+)
 * and holds it; when a real output comes back it closes it. On stdout it prints one line per change:
 *     mode kwin    no real display: the virtual one is up (stream it with Sunshine's capture = kwin)
 *     mode kms     a real display is connected (capture = kms)
 * Diagnostics go to stderr.
 *
 * The virtual output's size: "<width> <height> <scale*256>" in $XDG_STATE_HOME/sunshine-headless
 * (default ~/.local/state/sunshine-headless), else 1920x1080 at scale 1.
 *   --force   create the virtual output even while a real display is connected (testing)
 *
 * KWin only offers this protocol to clients a desktop file grants it to: install the .desktop file next to this
 * source (X-KDE-Wayland-Interfaces=zkde_screencast_unstable_v1, Exec = the installed path).
 *
 * SPDX-License-Identifier: AGPL-3.0-or-later
 */
#define _GNU_SOURCE
#include <errno.h>
#include <poll.h>
#include <signal.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <time.h>
#include <wayland-client.h>

#include "zkde-screencast-unstable-v1-client-protocol.h"

#define VIRTUAL_NAME "Virtual-sunshine"
#define MAX_OUTPUTS 32

struct output {
    struct wl_output *wl;
    uint32_t global;
    char name[64];
    int named;
};

static struct wl_display *display;
static struct wl_registry *registry;
static struct zkde_screencast_unstable_v1 *screencast;
static uint32_t screencast_version;
static struct zkde_screencast_stream_unstable_v1 *stream;
static struct output outputs[MAX_OUTPUTS];
static int force;
static const char *last_mode = "";
static double retry_at;                 /* monotonic seconds; 0 = no retry pending */
static int failures;
static volatile sig_atomic_t stop;

static double now(void) {
    struct timespec t;
    clock_gettime(CLOCK_MONOTONIC, &t);
    return t.tv_sec + t.tv_nsec / 1e9;
}

static void say_mode(const char *mode) {
    if (strcmp(mode, last_mode) == 0)
        return;
    last_mode = mode;
    printf("mode %s\n", mode);
    fflush(stdout);
}

static int real_outputs(void) {
    int n = 0;
    for (int i = 0; i < MAX_OUTPUTS; i++)
        if (outputs[i].wl && outputs[i].named && strcmp(outputs[i].name, VIRTUAL_NAME) != 0)
            n++;
    return n;
}

static int unnamed_outputs(void) {
    int n = 0;
    for (int i = 0; i < MAX_OUTPUTS; i++)
        if (outputs[i].wl && !outputs[i].named)
            n++;
    return n;
}

static void read_size(int *w, int *h, int *scale256) {
    *w = 1920, *h = 1080, *scale256 = 256;
    char path[512];
    const char *state = getenv("XDG_STATE_HOME");
    if (state && *state)
        snprintf(path, sizeof path, "%s/sunshine-headless", state);
    else
        snprintf(path, sizeof path, "%s/.local/state/sunshine-headless", getenv("HOME") ? getenv("HOME") : ".");
    FILE *f = fopen(path, "r");
    if (!f)
        return;
    long a, b, c;
    if (fscanf(f, "%ld %ld %ld", &a, &b, &c) == 3 && a >= 320 && b >= 200 && a <= 16384 && b <= 16384 && c >= 64)
        *w = (int)a, *h = (int)b, *scale256 = (int)c;
    fclose(f);
}

/* ---- the virtual output's stream */
static void on_closed(void *data, struct zkde_screencast_stream_unstable_v1 *s) {
    (void)data;
    fprintf(stderr, "kwin-virtual-output: closed\n");
    zkde_screencast_stream_unstable_v1_destroy(s);
    if (s == stream) {
        stream = NULL;
        retry_at = now() + 2;           /* KWin closed it under us: open it again if it is still needed */
    }
}

static void on_created(void *data, struct zkde_screencast_stream_unstable_v1 *s, uint32_t node) {
    (void)data, (void)s;
    failures = 0;
    fprintf(stderr, "kwin-virtual-output: created (pipewire node %u)\n", node);
}

static void on_failed(void *data, struct zkde_screencast_stream_unstable_v1 *s, const char *error) {
    (void)data;
    fprintf(stderr, "kwin-virtual-output: failed: %s\n", error ? error : "unknown error");
    zkde_screencast_stream_unstable_v1_destroy(s);
    if (s == stream) {
        stream = NULL;
        failures++;
        retry_at = now() + (failures < 6 ? 2 << failures : 120);
    }
}

static void on_serial(void *data, struct zkde_screencast_stream_unstable_v1 *s, uint32_t hi, uint32_t lo) {
    (void)data, (void)s;
    failures = 0;
    fprintf(stderr, "kwin-virtual-output: created (serial %llu)\n", ((unsigned long long)hi << 32) | lo);
}

static const struct zkde_screencast_stream_unstable_v1_listener stream_listener = {
    .closed = on_closed, .created = on_created, .failed = on_failed, .serial = on_serial,
};

static void open_virtual(void) {
    if (stream || !screencast)
        return;
    if (screencast_version < 2) {
        fprintf(stderr, "kwin-virtual-output: the compositor's screencast protocol is too old (v%u)\n",
                screencast_version);
        return;
    }
    int w, h, scale256;
    read_size(&w, &h, &scale256);
    stream = zkde_screencast_unstable_v1_stream_virtual_output(screencast, VIRTUAL_NAME, w, h, scale256,
                                                               ZKDE_SCREENCAST_UNSTABLE_V1_POINTER_EMBEDDED);
    zkde_screencast_stream_unstable_v1_add_listener(stream, &stream_listener, NULL);
    fprintf(stderr, "kwin-virtual-output: asking for %s %dx%d scale %.2f\n", VIRTUAL_NAME, w, h, scale256 / 256.0);
}

static void close_virtual(void) {
    if (!stream)
        return;
    zkde_screencast_stream_unstable_v1_close(stream);
    stream = NULL;
}

static void update(void) {
    if (unnamed_outputs())
        return;                         /* wait until every output said its name */
    int need = force || real_outputs() == 0;
    if (need) {
        if (!stream && (retry_at == 0 || now() >= retry_at)) {
            retry_at = 0;
            open_virtual();
        }
        say_mode(real_outputs() == 0 ? "kwin" : "kms");
    } else {
        close_virtual();
        retry_at = 0;
        say_mode("kms");
    }
}

/* ---- wl_output: we only need each output's name (v4) */
static void out_geometry(void *d, struct wl_output *o, int32_t x, int32_t y, int32_t pw, int32_t ph, int32_t sp,
                         const char *make, const char *model, int32_t tr) {
    (void)d, (void)o, (void)x, (void)y, (void)pw, (void)ph, (void)sp, (void)make, (void)model, (void)tr;
}
static void out_mode(void *d, struct wl_output *o, uint32_t f, int32_t w, int32_t h, int32_t r) {
    (void)d, (void)o, (void)f, (void)w, (void)h, (void)r;
}
static void out_done(void *d, struct wl_output *o) { (void)d, (void)o; }
static void out_scale(void *d, struct wl_output *o, int32_t f) { (void)d, (void)o, (void)f; }
static void out_name(void *data, struct wl_output *o, const char *name) {
    (void)o;
    struct output *out = data;
    snprintf(out->name, sizeof out->name, "%s", name ? name : "");
    out->named = 1;
}
static void out_description(void *d, struct wl_output *o, const char *s) { (void)d, (void)o, (void)s; }

static const struct wl_output_listener output_listener = {
    .geometry = out_geometry, .mode = out_mode, .done = out_done, .scale = out_scale,
    .name = out_name, .description = out_description,
};

/* ---- registry */
static void global_add(void *data, struct wl_registry *r, uint32_t id, const char *iface, uint32_t version) {
    (void)data;
    if (strcmp(iface, wl_output_interface.name) == 0) {
        if (version < 4) {
            fprintf(stderr, "kwin-virtual-output: wl_output v%u has no names; need v4\n", version);
            return;
        }
        for (int i = 0; i < MAX_OUTPUTS; i++)
            if (!outputs[i].wl) {
                outputs[i] = (struct output){.global = id};
                outputs[i].wl = wl_registry_bind(r, id, &wl_output_interface, 4);
                wl_output_add_listener(outputs[i].wl, &output_listener, &outputs[i]);
                break;
            }
    } else if (strcmp(iface, zkde_screencast_unstable_v1_interface.name) == 0) {
        screencast_version = version < 6 ? version : 6;
        screencast = wl_registry_bind(r, id, &zkde_screencast_unstable_v1_interface, screencast_version);
    }
}

static void global_remove(void *data, struct wl_registry *r, uint32_t id) {
    (void)data, (void)r;
    for (int i = 0; i < MAX_OUTPUTS; i++)
        if (outputs[i].wl && outputs[i].global == id) {
            if (wl_proxy_get_version((struct wl_proxy *)outputs[i].wl) >= 3)
                wl_output_release(outputs[i].wl);
            else
                wl_output_destroy(outputs[i].wl);
            outputs[i] = (struct output){0};
        }
}

static const struct wl_registry_listener registry_listener = {.global = global_add, .global_remove = global_remove};

static void on_signal(int sig) { (void)sig; stop = 1; }

int main(int argc, char **argv) {
    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--force") == 0)
            force = 1;
        else {
            fprintf(stderr, "usage: %s [--force]\n", argv[0]);
            return 2;
        }
    }
    struct sigaction sa = {.sa_handler = on_signal};
    sigemptyset(&sa.sa_mask);
    sigaction(SIGINT, &sa, NULL);
    sigaction(SIGTERM, &sa, NULL);

    display = wl_display_connect(NULL);
    if (!display) {
        fprintf(stderr, "kwin-virtual-output: can't connect to the Wayland display (%s)\n", strerror(errno));
        return 1;
    }
    registry = wl_display_get_registry(display);
    wl_registry_add_listener(registry, &registry_listener, NULL);
    wl_display_roundtrip(display);      /* globals */
    wl_display_roundtrip(display);      /* output names */
    if (!screencast) {
        fprintf(stderr, "kwin-virtual-output: the compositor doesn't offer zkde_screencast_unstable_v1 to this "
                        "program (not KWin, or no desktop file grants it: X-KDE-Wayland-Interfaces)\n");
        return 1;
    }
    update();

    struct pollfd p = {.fd = wl_display_get_fd(display), .events = POLLIN};
    while (!stop) {
        wl_display_flush(display);
        int timeout = retry_at > 0 ? (int)((retry_at - now()) * 1000) + 10 : -1;
        if (retry_at > 0 && timeout < 0)
            timeout = 0;
        int r = poll(&p, 1, timeout);
        if (r < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        if (r > 0 && wl_display_dispatch(display) < 0)
            break;
        update();
    }
    close_virtual();
    wl_display_flush(display);
    wl_display_disconnect(display);
    return 0;
}
