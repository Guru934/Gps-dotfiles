/* gps-clip-test-source — Minimal Wayland data-control source helper for acceptance tests.
 *
 * Publishes an offer with explicit MIME types, reads payload from stdin (never argv),
 * and optionally pauses mid-transfer on a FIFO barrier during send() so tests can
 * exercise real Wayland offer replacement while a capture pipe is open.
 */
#define _GNU_SOURCE
#include <errno.h>
#include <fcntl.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/stat.h>
#include <unistd.h>
#include <wayland-client.h>

#include "ext-data-control-v1-client-protocol.h"
#include "wlr-data-control-unstable-v1-client-protocol.h"

struct State {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_seat *seat;
    struct ext_data_control_manager_v1 *ext_mgr;
    struct ext_data_control_device_v1 *ext_dev;
    struct ext_data_control_source_v1 *ext_src;
    struct zwlr_data_control_manager_v1 *wlr_mgr;
    struct zwlr_data_control_device_v1 *wlr_dev;
    struct zwlr_data_control_source_v1 *wlr_src;
    uint8_t *payload;
    size_t payload_len;
    const char *hold_ready;
    const char *hold_fifo;
    bool hold_used;
    bool cancelled;
    bool sent;
    bool once;
};

static void write_all(int fd, const uint8_t *buf, size_t len) {
    size_t off = 0;
    while (off < len) {
        ssize_t w = write(fd, buf + off, len - off);
        if (w < 0) {
            if (errno == EINTR)
                continue;
            break;
        }
        off += (size_t)w;
    }
}

static void handle_send(struct State *st, int fd) {
    if (st->hold_ready && st->hold_fifo && !st->hold_used && st->payload_len > 1) {
        st->hold_used = true;
        size_t first_half = st->payload_len / 2;
        write_all(fd, st->payload, first_half);
        if (mkfifo(st->hold_fifo, 0600) == 0 || errno == EEXIST) {
            int rfd = open(st->hold_fifo, O_RDWR | O_CLOEXEC);
            FILE *rf = fopen(st->hold_ready, "w");
            if (rf) {
                fprintf(rf, "ready\n");
                fclose(rf);
            }
            if (rfd >= 0) {
                char b;
                struct pollfd pfd = {.fd = rfd, .events = POLLIN};
                if (poll(&pfd, 1, 15000) > 0) {
                    ssize_t ign = read(rfd, &b, 1);
                    (void)ign;
                }
                close(rfd);
            }
        }
        write_all(fd, st->payload + first_half, st->payload_len - first_half);
    } else {
        write_all(fd, st->payload, st->payload_len);
    }
    close(fd);
    st->sent = true;
}

static void ext_send(void *data, struct ext_data_control_source_v1 *src, const char *mime, int fd) {
    (void)src;
    (void)mime;
    handle_send((struct State *)data, fd);
}
static void ext_cancelled(void *data, struct ext_data_control_source_v1 *src) {
    (void)src;
    ((struct State *)data)->cancelled = true;
}
static const struct ext_data_control_source_v1_listener ext_src_listener = {
    .send = ext_send,
    .cancelled = ext_cancelled,
};

static void wlr_send(void *data, struct zwlr_data_control_source_v1 *src, const char *mime, int fd) {
    (void)src;
    (void)mime;
    handle_send((struct State *)data, fd);
}
static void wlr_cancelled(void *data, struct zwlr_data_control_source_v1 *src) {
    (void)src;
    ((struct State *)data)->cancelled = true;
}
static const struct zwlr_data_control_source_v1_listener wlr_src_listener = {
    .send = wlr_send,
    .cancelled = wlr_cancelled,
};

static void on_global(void *data, struct wl_registry *reg, uint32_t name,
                      const char *iface, uint32_t version) {
    struct State *st = (struct State *)data;
    if (strcmp(iface, wl_seat_interface.name) == 0 && !st->seat) {
        st->seat = wl_registry_bind(reg, name, &wl_seat_interface, 1);
    } else if (strcmp(iface, ext_data_control_manager_v1_interface.name) == 0 && !st->ext_mgr) {
        st->ext_mgr = wl_registry_bind(reg, name, &ext_data_control_manager_v1_interface,
                                       version < 1 ? version : 1);
    } else if (strcmp(iface, zwlr_data_control_manager_v1_interface.name) == 0 && !st->wlr_mgr) {
        st->wlr_mgr = wl_registry_bind(reg, name, &zwlr_data_control_manager_v1_interface,
                                       version < 2 ? version : 2);
    }
}
static void on_global_remove(void *d, struct wl_registry *r, uint32_t n) { (void)d; (void)r; (void)n; }
static const struct wl_registry_listener reg_listener = {
    .global = on_global,
    .global_remove = on_global_remove,
};

int main(int argc, char **argv) {
    signal(SIGPIPE, SIG_IGN);
    struct State st = {0};
    const char *mimes[64];
    size_t n_mimes = 0;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--mime") == 0 && i + 1 < argc && n_mimes < 64) {
            mimes[n_mimes++] = argv[++i];
        } else if (strcmp(argv[i], "--hold-ready") == 0 && i + 1 < argc) {
            st.hold_ready = argv[++i];
        } else if (strcmp(argv[i], "--hold-fifo") == 0 && i + 1 < argc) {
            st.hold_fifo = argv[++i];
        } else if (strcmp(argv[i], "--once") == 0) {
            st.once = true;
        } else {
            return 2;
        }
    }
    if (n_mimes == 0)
        return 2;

    size_t cap = 4096;
    st.payload = malloc(cap);
    if (!st.payload)
        return 1;
    for (;;) {
        if (st.payload_len == cap) {
            if (cap >= 2 * 1024 * 1024)
                break;
            cap *= 2;
            uint8_t *nb = realloc(st.payload, cap);
            if (!nb)
                return 1;
            st.payload = nb;
        }
        ssize_t r = read(STDIN_FILENO, st.payload + st.payload_len, cap - st.payload_len);
        if (r <= 0)
            break;
        st.payload_len += (size_t)r;
    }

    st.display = wl_display_connect(NULL);
    if (!st.display)
        return 1;
    st.registry = wl_display_get_registry(st.display);
    wl_registry_add_listener(st.registry, &reg_listener, &st);
    wl_display_roundtrip(st.display);
    if (!st.seat || (!st.ext_mgr && !st.wlr_mgr))
        return 1;

    if (st.ext_mgr) {
        st.ext_dev = ext_data_control_manager_v1_get_data_device(st.ext_mgr, st.seat);
        st.ext_src = ext_data_control_manager_v1_create_data_source(st.ext_mgr);
        ext_data_control_source_v1_add_listener(st.ext_src, &ext_src_listener, &st);
        for (size_t i = 0; i < n_mimes; i++)
            ext_data_control_source_v1_offer(st.ext_src, mimes[i]);
        ext_data_control_device_v1_set_selection(st.ext_dev, st.ext_src);
    } else {
        st.wlr_dev = zwlr_data_control_manager_v1_get_data_device(st.wlr_mgr, st.seat);
        st.wlr_src = zwlr_data_control_manager_v1_create_data_source(st.wlr_mgr);
        zwlr_data_control_source_v1_add_listener(st.wlr_src, &wlr_src_listener, &st);
        for (size_t i = 0; i < n_mimes; i++)
            zwlr_data_control_source_v1_offer(st.wlr_src, mimes[i]);
        zwlr_data_control_device_v1_set_selection(st.wlr_dev, st.wlr_src);
    }
    wl_display_roundtrip(st.display);
    while (!st.cancelled && !(st.once && st.sent)) {
        if (wl_display_dispatch(st.display) < 0)
            break;
    }
    free(st.payload);
    wl_display_disconnect(st.display);
    return 0;
}
