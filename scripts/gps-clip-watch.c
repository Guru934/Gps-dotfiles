/* gps-clip-watch — Offer-consistent Wayland clipboard text watcher for GPS.
 *
 * Binds ext_data_control_manager_v1 (preferred) or zwlr_data_control_manager_v1
 * over a pre-validated Wayland socket FD (--wayland-fd) or explicit display,
 * collects all MIME types belonging to each individual selection offer before
 * calling receive(), rejects missing/malformed/ambiguous/sensitive offers
 * without invoking receive(), and binds the exact offer MIME list to the
 * captured payload bytes passed to gps-clip-store.
 */
#define _GNU_SOURCE
#include <ctype.h>
#include <errno.h>
#include <fcntl.h>
#include <limits.h>
#include <poll.h>
#include <signal.h>
#include <stdbool.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <strings.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/types.h>
#include <sys/wait.h>
#include <time.h>
#include <unistd.h>
#include <wayland-client.h>

#include "ext-data-control-v1-client-protocol.h"
#include "wlr-data-control-unstable-v1-client-protocol.h"

#define MAX_OFFER_MIMES 256
#define MAX_MIME_LEN 256
#define DEFAULT_MAX_BYTES (1024 * 1024)
#define DEFAULT_TRANSFER_TIMEOUT_MS 20000
#define DEFAULT_STORE_TIMEOUT_MS 25000

static volatile sig_atomic_t g_stop_requested = 0;
static int g_event_log_fd = -1;

static void on_signal(int sig) {
    (void)sig;
    g_stop_requested = 1;
}

static uint64_t monotonic_ms(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (uint64_t)ts.tv_sec * 1000ULL + (uint64_t)(ts.tv_nsec / 1000000ULL);
}

static const char *get_invocation(void) {
    const char *inv = getenv("INVOCATION_ID");
    return (inv && inv[0] != '\0') ? inv : "";
}

static void emit_event_line(const char *line, size_t len) {
    fwrite(line, 1, len, stdout);
    fflush(stdout);
    if (g_event_log_fd >= 0) {
        size_t off = 0;
        while (off < len) {
            ssize_t w = write(g_event_log_fd, line + off, len - off);
            if (w < 0) {
                if (errno == EINTR)
                    continue;
                break;
            }
            off += (size_t)w;
        }
    }
}

static size_t json_buf_escaped(char *dst, size_t cap, size_t pos, const char *s) {
    if (pos < cap) dst[pos++] = '"';
    for (const unsigned char *p = (const unsigned char *)s; *p; p++) {
        unsigned char c = *p;
        if (c == '"' || c == '\\') {
            if (pos + 2 < cap) {
                dst[pos++] = '\\';
                dst[pos++] = (char)c;
            }
        } else if (c < 0x20 || c == 0x7f) {
            if (pos + 6 < cap) {
                pos += (size_t)snprintf(dst + pos, cap - pos, "\\u%04x", c);
            }
        } else {
            if (pos < cap) dst[pos++] = (char)c;
        }
    }
    if (pos < cap) dst[pos++] = '"';
    return pos;
}

static void emit_event(uint64_t offer_seq, const char *outcome, size_t mime_count,
                       bool stored, ssize_t item_id) {
    char line[512];
    size_t pos = 0;
    int n = snprintf(line + pos, sizeof(line) - pos, "GPS_CLIP_EVENT {\"invocation\":");
    if (n > 0) pos += (size_t)n;
    pos = json_buf_escaped(line, sizeof(line) - 1, pos, get_invocation());
    n = snprintf(line + pos, sizeof(line) - pos, ",\"offer_seq\":%llu,\"outcome\":",
                 (unsigned long long)offer_seq);
    if (n > 0 && pos + (size_t)n < sizeof(line)) pos += (size_t)n;
    pos = json_buf_escaped(line, sizeof(line) - 1, pos, outcome);
    n = snprintf(line + pos, sizeof(line) - pos, ",\"mime_count\":%zu,\"stored\":%s",
                 mime_count, stored ? "true" : "false");
    if (n > 0 && pos + (size_t)n < sizeof(line)) pos += (size_t)n;
    if (item_id > 0) {
        n = snprintf(line + pos, sizeof(line) - pos, ",\"item_id\":%zd", item_id);
        if (n > 0 && pos + (size_t)n < sizeof(line)) pos += (size_t)n;
    }
    if (pos + 2 < sizeof(line)) {
        line[pos++] = '}';
        line[pos++] = '\n';
        line[pos] = '\0';
        emit_event_line(line, pos);
    }
}

static bool is_token_char(unsigned char c) {
    if (isalnum(c))
        return true;
    switch (c) {
        case '!': case '#': case '$': case '&': case '^':
        case '_': case '.': case '+': case '-':
            return true;
        default:
            return false;
    }
}

static bool is_valid_mime_string(const char *s) {
    if (!s || s[0] == '\0')
        return false;
    size_t len = strlen(s);
    if (len == 0 || len > MAX_MIME_LEN)
        return false;
    for (size_t i = 0; i < len; i++) {
        unsigned char c = (unsigned char)s[i];
        if (c < 0x20 || c == 0x7f)
            return false;
    }
    /* Standard X11/Wayland text atom names */
    if (strcmp(s, "UTF8_STRING") == 0 || strcmp(s, "TEXT") == 0 ||
        strcmp(s, "STRING") == 0 || strcmp(s, "COMPOUND_TEXT") == 0) {
        return true;
    }
    /* Must be type/subtype[;params...] with no whitespace in type/subtype */
    const char *semi = strchr(s, ';');
    size_t main_len = semi ? (size_t)(semi - s) : len;
    const char *slash = memchr(s, '/', main_len);
    if (!slash)
        return false;
    size_t type_len = (size_t)(slash - s);
    size_t sub_len = main_len - type_len - 1;
    if (type_len == 0 || sub_len == 0)
        return false;
    for (size_t i = 0; i < type_len; i++) {
        if (!is_token_char((unsigned char)s[i]))
            return false;
    }
    for (size_t i = type_len + 1; i < main_len; i++) {
        if (!is_token_char((unsigned char)s[i]))
            return false;
    }
    return true;
}

static bool contains_case_insensitive(const char *haystack, const char *needle) {
    size_t nlen = strlen(needle);
    if (nlen == 0)
        return true;
    for (const char *p = haystack; *p; p++) {
        if (strncasecmp(p, needle, nlen) == 0)
            return true;
    }
    return false;
}

static bool is_sensitive_mime(const char *mime) {
    return contains_case_insensitive(mime, "passwordManagerHint") ||
           contains_case_insensitive(mime, "password-manager-hint") ||
           contains_case_insensitive(mime, "x-passwordmanager");
}

static int text_mime_priority(const char *mime) {
    /* Lower number = higher priority; 0 = not a text MIME type */
    if (strcasecmp(mime, "text/plain;charset=utf-8") == 0 ||
        strcasecmp(mime, "text/plain; charset=utf-8") == 0 ||
        strcasecmp(mime, "text/plain;charset=UTF-8") == 0) {
        return 1;
    }
    if (strcasecmp(mime, "text/plain") == 0)
        return 2;
    if (strcmp(mime, "UTF8_STRING") == 0)
        return 3;
    if (strcmp(mime, "TEXT") == 0)
        return 4;
    if (strcmp(mime, "STRING") == 0)
        return 5;
    if (strcmp(mime, "COMPOUND_TEXT") == 0)
        return 6;
    if (strncasecmp(mime, "text/", 5) == 0)
        return 7;
    return 0;
}

struct Offer {
    void *proxy;
    bool is_ext;
    char *mimes[MAX_OFFER_MIMES];
    size_t n_mimes;
    bool sensitive;
    bool malformed;
    bool overflow;
    bool oom;
};

static void offer_destroy_proxy(struct Offer *o) {
    if (!o || !o->proxy)
        return;
    if (o->is_ext) {
        ext_data_control_offer_v1_destroy((struct ext_data_control_offer_v1 *)o->proxy);
    } else {
        zwlr_data_control_offer_v1_destroy((struct zwlr_data_control_offer_v1 *)o->proxy);
    }
    o->proxy = NULL;
}

static void offer_free(struct Offer *o) {
    if (!o)
        return;
    offer_destroy_proxy(o);
    for (size_t i = 0; i < o->n_mimes; i++) {
        free(o->mimes[i]);
        o->mimes[i] = NULL;
    }
    free(o);
}

static void offer_add_mime(struct Offer *o, const char *mime) {
    if (!o)
        return;
    if (mime && is_sensitive_mime(mime)) {
        o->sensitive = true;
    }
    if (!is_valid_mime_string(mime)) {
        o->malformed = true;
        return;
    }
    if (o->n_mimes >= MAX_OFFER_MIMES) {
        o->overflow = true;
        return;
    }
    char *dup = strdup(mime);
    if (!dup) {
        o->oom = true;
        return;
    }
    o->mimes[o->n_mimes++] = dup;
}

struct Transfer {
    uint64_t offer_seq;
    char *mimes[MAX_OFFER_MIMES];
    size_t n_mimes;
    char *selected_mime;
    int pipe_fd;
    uint8_t *buf;
    size_t len;
    size_t cap;
    uint64_t started_ms;
    bool active;
};

struct App {
    struct wl_display *display;
    struct wl_registry *registry;
    struct wl_seat *seat;
    struct ext_data_control_manager_v1 *ext_mgr;
    struct ext_data_control_device_v1 *ext_dev;
    struct zwlr_data_control_manager_v1 *wlr_mgr;
    struct zwlr_data_control_device_v1 *wlr_dev;
    bool use_ext;
    bool finished;

    const char *store_path;
    size_t max_bytes;
    uint64_t transfer_timeout_ms;
    uint64_t store_timeout_ms;
    uint64_t offer_seq;

    struct Offer *current_offer;
    struct Offer *pending_offer;
    uint64_t pending_offer_seq;
    struct Transfer xfer;
};

static void transfer_reset(struct Transfer *x) {
    if (x->pipe_fd >= 0) {
        close(x->pipe_fd);
        x->pipe_fd = -1;
    }
    for (size_t i = 0; i < x->n_mimes; i++) {
        free(x->mimes[i]);
        x->mimes[i] = NULL;
    }
    x->n_mimes = 0;
    free(x->selected_mime);
    x->selected_mime = NULL;
    free(x->buf);
    x->buf = NULL;
    x->len = 0;
    x->cap = 0;
    x->offer_seq = 0;
    x->started_ms = 0;
    x->active = false;
}

static const char *evaluate_offer(struct Offer *o, uint64_t seq, const char **out_selected) {
    *out_selected = NULL;
    if (o->oom || o->overflow) {
        return "rejected_ambiguous_mime";
    }
    if (o->sensitive) {
        return "rejected_sensitive_mime";
    }
    if (o->n_mimes == 0) {
        return "rejected_missing_mime";
    }
    if (o->malformed) {
        return "rejected_malformed_mime";
    }
    int best_prio = 999;
    const char *best_mime = NULL;
    for (size_t i = 0; i < o->n_mimes; i++) {
        int p = text_mime_priority(o->mimes[i]);
        if (p > 0 && p < best_prio) {
            best_prio = p;
            best_mime = o->mimes[i];
        }
    }
    if (!best_mime) {
        return "rejected_non_text";
    }
    (void)seq;
    *out_selected = best_mime;
    return NULL;
}

static void start_offer_transfer(struct App *app, struct Offer *o, uint64_t seq) {
    const char *selected = NULL;
    const char *reject_reason = evaluate_offer(o, seq, &selected);
    if (reject_reason) {
        emit_event(seq, reject_reason, o->n_mimes, false, 0);
        offer_free(o);
        return;
    }

    int fds[2];
    if (pipe2(fds, O_CLOEXEC) != 0) {
        emit_event(seq, "rejected_pipe_error", o->n_mimes, false, 0);
        offer_free(o);
        return;
    }
    int flags = fcntl(fds[0], F_GETFL, 0);
    if (flags >= 0) {
        fcntl(fds[0], F_SETFL, flags | O_NONBLOCK);
    }

    if (o->is_ext) {
        ext_data_control_offer_v1_receive((struct ext_data_control_offer_v1 *)o->proxy, selected, fds[1]);
    } else {
        zwlr_data_control_offer_v1_receive((struct zwlr_data_control_offer_v1 *)o->proxy, selected, fds[1]);
    }
    wl_display_flush(app->display);
    close(fds[1]);

    app->xfer.offer_seq = seq;
    app->xfer.n_mimes = o->n_mimes;
    for (size_t i = 0; i < o->n_mimes; i++) {
        app->xfer.mimes[i] = o->mimes[i];
        o->mimes[i] = NULL;
    }
    o->n_mimes = 0;
    app->xfer.selected_mime = strdup(selected);
    app->xfer.pipe_fd = fds[0];
    app->xfer.cap = 4096;
    app->xfer.buf = malloc(app->xfer.cap);
    app->xfer.len = 0;
    app->xfer.started_ms = monotonic_ms();
    app->xfer.active = (app->xfer.selected_mime != NULL && app->xfer.buf != NULL);
    if (!app->xfer.active) {
        size_t n_mimes = app->xfer.n_mimes;
        transfer_reset(&app->xfer);
        emit_event(seq, "rejected_oom", n_mimes, false, 0);
    }

    /* Keep proxy only in app->current_offer until replaced or done */
    if (app->current_offer && app->current_offer != o) {
        offer_free(app->current_offer);
    }
    app->current_offer = o;
}

static void handle_selection_proxy(struct App *app, void *proxy) {
    app->offer_seq++;
    uint64_t seq = app->offer_seq;

    if (!proxy) {
        /* Selection cleared */
        if (app->pending_offer) {
            offer_free(app->pending_offer);
            app->pending_offer = NULL;
            app->pending_offer_seq = 0;
        }
        if (app->current_offer) {
            offer_free(app->current_offer);
            app->current_offer = NULL;
        }
        emit_event(seq, "selection_cleared", 0, false, 0);
        return;
    }

    struct Offer *o = wl_proxy_get_user_data((struct wl_proxy *)proxy);
    if (!o) {
        emit_event(seq, "rejected_missing_mime", 0, false, 0);
        return;
    }

    /* Destroy previous offer's Wayland proxy per protocol spec, but NEVER touch
     * app->xfer's copied MIME metadata for any active pipe transfer! */
    if (app->current_offer && app->current_offer != o) {
        offer_free(app->current_offer);
        app->current_offer = NULL;
    }

    if (app->xfer.active) {
        /* An earlier offer is still draining its receive() pipe.
         * Validate sensitive/malformed offers immediately so their acks are timely,
         * otherwise queue as pending_offer (keeping its own bound Offer object). */
        const char *selected = NULL;
        const char *reject_reason = evaluate_offer(o, seq, &selected);
        if (reject_reason) {
            emit_event(seq, reject_reason, o->n_mimes, false, 0);
            offer_free(o);
            return;
        }
        if (app->pending_offer) {
            emit_event(app->pending_offer_seq, "rejected_superseded",
                       app->pending_offer->n_mimes, false, 0);
            offer_free(app->pending_offer);
        }
        app->pending_offer = o;
        app->pending_offer_seq = seq;
        return;
    }

    start_offer_transfer(app, o, seq);
}

static int write_all_fd(int fd, const void *buf, size_t len) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t off = 0;
    while (off < len) {
        ssize_t w = write(fd, p + off, len - off);
        if (w < 0) {
            if (errno == EINTR)
                continue;
            return -1;
        }
        off += (size_t)w;
    }
    return 0;
}

static int build_meta_memfd(const struct Transfer *x) {
    int mfd = memfd_create("gps-clip-meta", MFD_CLOEXEC);
    if (mfd < 0)
        return -1;
    FILE *fp = fdopen(dup(mfd), "w");
    if (!fp) {
        close(mfd);
        return -1;
    }
    fprintf(fp, "{\"version\":1,\"offer_seq\":%llu,\"state\":\"data\",\"selected_mime\":",
            (unsigned long long)x->offer_seq);
    {
        char esc[512];
        size_t n = json_buf_escaped(esc, sizeof(esc) - 1, 0, x->selected_mime);
        fwrite(esc, 1, n, fp);
    }
    fprintf(fp, ",\"offered_mimes\":[");
    for (size_t i = 0; i < x->n_mimes; i++) {
        if (i > 0)
            fputc(',', fp);
        char esc[512];
        size_t n = json_buf_escaped(esc, sizeof(esc) - 1, 0, x->mimes[i]);
        fwrite(esc, 1, n, fp);
    }
    fprintf(fp, "]}\n");
    if (fflush(fp) != 0 || ferror(fp)) {
        fclose(fp);
        close(mfd);
        return -1;
    }
    fclose(fp);
    if (lseek(mfd, 0, SEEK_SET) < 0) {
        close(mfd);
        return -1;
    }
    return mfd;
}

static void invoke_store(struct App *app, const struct Transfer *x) {
    int pay_fd = memfd_create("gps-clip-payload", MFD_CLOEXEC);
    if (pay_fd < 0) {
        emit_event(x->offer_seq, "rejected_store_error", x->n_mimes, false, 0);
        return;
    }
    if (write_all_fd(pay_fd, x->buf, x->len) != 0 || lseek(pay_fd, 0, SEEK_SET) < 0) {
        close(pay_fd);
        emit_event(x->offer_seq, "rejected_store_error", x->n_mimes, false, 0);
        return;
    }

    int meta_fd = build_meta_memfd(x);
    if (meta_fd < 0) {
        close(pay_fd);
        emit_event(x->offer_seq, "rejected_store_error", x->n_mimes, false, 0);
        return;
    }

    int res_pipe[2];
    if (pipe2(res_pipe, O_CLOEXEC) != 0) {
        close(pay_fd);
        close(meta_fd);
        emit_event(x->offer_seq, "rejected_store_error", x->n_mimes, false, 0);
        return;
    }

    pid_t pid = fork();
    if (pid < 0) {
        close(pay_fd);
        close(meta_fd);
        close(res_pipe[0]);
        close(res_pipe[1]);
        emit_event(x->offer_seq, "rejected_store_error", x->n_mimes, false, 0);
        return;
    }

    if (pid == 0) {
        /* Child: wire stdin = pay_fd, keep meta_fd and res_pipe[1] inheritable */
        if (dup2(pay_fd, STDIN_FILENO) < 0)
            _exit(127);
        if (pay_fd != STDIN_FILENO)
            close(pay_fd);
        close(res_pipe[0]);

        /* Move meta_fd and res_pipe[1] out of stdio if needed and clear FD_CLOEXEC */
        if (fcntl(meta_fd, F_SETFD, 0) < 0)
            _exit(127);
        if (fcntl(res_pipe[1], F_SETFD, 0) < 0)
            _exit(127);

        char meta_env[32], res_env[32];
        snprintf(meta_env, sizeof(meta_env), "%d", meta_fd);
        snprintf(res_env, sizeof(res_env), "%d", res_pipe[1]);
        setenv("GPS_CLIP_OFFER_META_FD", meta_env, 1);
        setenv("GPS_CLIP_RESULT_FD", res_env, 1);
        setenv("CLIPBOARD_STATE", "data", 1);

        char *const argv[] = {(char *)app->store_path, NULL};
        execv(app->store_path, argv);
        _exit(127);
    }

    close(pay_fd);
    close(meta_fd);
    close(res_pipe[1]);

    char res_buf[512];
    size_t res_len = 0;
    uint64_t deadline = monotonic_ms() + app->store_timeout_ms;
    bool child_done = false;
    int status = 0;

    while (!child_done) {
        uint64_t now = monotonic_ms();
        if (now >= deadline || g_stop_requested) {
            kill(pid, SIGKILL);
            waitpid(pid, &status, 0);
            child_done = true;
            break;
        }
        struct pollfd pfd = {.fd = res_pipe[0], .events = POLLIN};
        int wait_ms = (int)(deadline - now);
        if (wait_ms > 200)
            wait_ms = 200;
        int pr = poll(&pfd, 1, wait_ms);
        if (pr > 0 && (pfd.revents & POLLIN)) {
            if (res_len < sizeof(res_buf) - 1) {
                ssize_t r = read(res_pipe[0], res_buf + res_len, sizeof(res_buf) - 1 - res_len);
                if (r > 0)
                    res_len += (size_t)r;
            }
        }
        pid_t wp = waitpid(pid, &status, WNOHANG);
        if (wp == pid) {
            /* Drain any remaining bytes in res_pipe[0] */
            while (res_len < sizeof(res_buf) - 1) {
                ssize_t r = read(res_pipe[0], res_buf + res_len, sizeof(res_buf) - 1 - res_len);
                if (r <= 0)
                    break;
                res_len += (size_t)r;
            }
            child_done = true;
        }
    }
    close(res_pipe[0]);
    res_buf[res_len] = '\0';

    /* Parse simple outcome from res_buf ("outcome=...\n") */
    char outcome[64] = "rejected_store_error";
    bool stored = false;
    ssize_t item_id = 0;
    if (WIFEXITED(status) && res_len > 0) {
        char *line = res_buf;
        char *nl = strchr(line, '\n');
        if (nl)
            *nl = '\0';
        char *sp = strchr(line, ' ');
        if (sp)
            *sp = '\0';
        if (strncmp(line, "outcome=", 8) == 0 && line[8] != '\0') {
            snprintf(outcome, sizeof(outcome), "%.63s", line + 8);
            stored = (strcmp(outcome, "stored") == 0);
        }
        if (sp && strncmp(sp + 1, "item_id=", 8) == 0) {
            item_id = strtol(sp + 9, NULL, 10);
        }
    } else if (WIFEXITED(status) && WEXITSTATUS(status) == 0) {
        snprintf(outcome, sizeof(outcome), "stored");
        stored = true;
    }
    emit_event(x->offer_seq, outcome, x->n_mimes, stored, item_id);
}

static void finish_active_transfer(struct App *app) {
    struct Transfer *x = &app->xfer;
    if (!x->active)
        return;
    if (x->len == 0 || x->len > app->max_bytes) {
        emit_event(x->offer_seq, "rejected_size", x->n_mimes, false, 0);
    } else {
        invoke_store(app, x);
    }
    transfer_reset(x);
    if (app->pending_offer) {
        struct Offer *next = app->pending_offer;
        uint64_t next_seq = app->pending_offer_seq;
        app->pending_offer = NULL;
        app->pending_offer_seq = 0;
        start_offer_transfer(app, next, next_seq);
    }
}

/* --- ext_data_control_v1 listeners --- */
static void ext_offer_mime(void *data, struct ext_data_control_offer_v1 *offer, const char *mime) {
    (void)offer;
    offer_add_mime((struct Offer *)data, mime);
}
static const struct ext_data_control_offer_v1_listener ext_offer_listener = {
    .offer = ext_offer_mime,
};

static void ext_dev_data_offer(void *data, struct ext_data_control_device_v1 *dev,
                               struct ext_data_control_offer_v1 *id) {
    (void)data;
    (void)dev;
    struct Offer *o = calloc(1, sizeof(struct Offer));
    if (!o)
        return;
    o->proxy = id;
    o->is_ext = true;
    ext_data_control_offer_v1_add_listener(id, &ext_offer_listener, o);
}

static void ext_dev_selection(void *data, struct ext_data_control_device_v1 *dev,
                              struct ext_data_control_offer_v1 *id) {
    (void)dev;
    handle_selection_proxy((struct App *)data, id);
}

static void ext_dev_finished(void *data, struct ext_data_control_device_v1 *dev) {
    (void)dev;
    ((struct App *)data)->finished = true;
}

static void ext_dev_primary_selection(void *data, struct ext_data_control_device_v1 *dev,
                                      struct ext_data_control_offer_v1 *id) {
    (void)data;
    (void)dev;
    if (id) {
        struct Offer *o = wl_proxy_get_user_data((struct wl_proxy *)id);
        if (o)
            offer_free(o);
        else
            ext_data_control_offer_v1_destroy(id);
    }
}

static const struct ext_data_control_device_v1_listener ext_dev_listener = {
    .data_offer = ext_dev_data_offer,
    .selection = ext_dev_selection,
    .finished = ext_dev_finished,
    .primary_selection = ext_dev_primary_selection,
};

/* --- zwlr_data_control_unstable_v1 listeners --- */
static void wlr_offer_mime(void *data, struct zwlr_data_control_offer_v1 *offer, const char *mime) {
    (void)offer;
    offer_add_mime((struct Offer *)data, mime);
}
static const struct zwlr_data_control_offer_v1_listener wlr_offer_listener = {
    .offer = wlr_offer_mime,
};

static void wlr_dev_data_offer(void *data, struct zwlr_data_control_device_v1 *dev,
                               struct zwlr_data_control_offer_v1 *id) {
    (void)data;
    (void)dev;
    struct Offer *o = calloc(1, sizeof(struct Offer));
    if (!o)
        return;
    o->proxy = id;
    o->is_ext = false;
    zwlr_data_control_offer_v1_add_listener(id, &wlr_offer_listener, o);
}

static void wlr_dev_selection(void *data, struct zwlr_data_control_device_v1 *dev,
                              struct zwlr_data_control_offer_v1 *id) {
    (void)dev;
    handle_selection_proxy((struct App *)data, id);
}

static void wlr_dev_finished(void *data, struct zwlr_data_control_device_v1 *dev) {
    (void)dev;
    ((struct App *)data)->finished = true;
}

static void wlr_dev_primary_selection(void *data, struct zwlr_data_control_device_v1 *dev,
                                      struct zwlr_data_control_offer_v1 *id) {
    (void)data;
    (void)dev;
    if (id) {
        struct Offer *o = wl_proxy_get_user_data((struct wl_proxy *)id);
        if (o)
            offer_free(o);
        else
            zwlr_data_control_offer_v1_destroy(id);
    }
}

static const struct zwlr_data_control_device_v1_listener wlr_dev_listener = {
    .data_offer = wlr_dev_data_offer,
    .selection = wlr_dev_selection,
    .finished = wlr_dev_finished,
    .primary_selection = wlr_dev_primary_selection,
};

/* --- wl_registry --- */
static void on_global(void *data, struct wl_registry *reg, uint32_t name,
                      const char *interface, uint32_t version) {
    struct App *app = (struct App *)data;
    if (strcmp(interface, wl_seat_interface.name) == 0 && !app->seat) {
        app->seat = wl_registry_bind(reg, name, &wl_seat_interface, 1);
    } else if (strcmp(interface, ext_data_control_manager_v1_interface.name) == 0 && !app->ext_mgr) {
        app->ext_mgr = wl_registry_bind(reg, name, &ext_data_control_manager_v1_interface,
                                        version < 1 ? version : 1);
    } else if (strcmp(interface, zwlr_data_control_manager_v1_interface.name) == 0 && !app->wlr_mgr) {
        app->wlr_mgr = wl_registry_bind(reg, name, &zwlr_data_control_manager_v1_interface,
                                        version < 2 ? version : 2);
    }
}

static void on_global_remove(void *data, struct wl_registry *reg, uint32_t name) {
    (void)data;
    (void)reg;
    (void)name;
}

static const struct wl_registry_listener registry_listener = {
    .global = on_global,
    .global_remove = on_global_remove,
};

int main(int argc, char **argv) {
    int wayland_fd = -1;
    const char *wayland_display = NULL;
    const char *store_path = NULL;
    size_t max_bytes = DEFAULT_MAX_BYTES;
    uint64_t transfer_timeout_ms = DEFAULT_TRANSFER_TIMEOUT_MS;
    uint64_t store_timeout_ms = DEFAULT_STORE_TIMEOUT_MS;

    for (int i = 1; i < argc; i++) {
        if (strcmp(argv[i], "--wayland-fd") == 0 && i + 1 < argc) {
            char *end = NULL;
            long v = strtol(argv[++i], &end, 10);
            if (!end || *end != '\0' || v < 3 || v > INT_MAX) {
                fprintf(stderr, "gps-clip-watch: invalid --wayland-fd\n");
                return 2;
            }
            wayland_fd = (int)v;
        } else if (strcmp(argv[i], "--wayland-display") == 0 && i + 1 < argc) {
            wayland_display = argv[++i];
        } else if (strcmp(argv[i], "--store") == 0 && i + 1 < argc) {
            store_path = argv[++i];
        } else if (strcmp(argv[i], "--max-bytes") == 0 && i + 1 < argc) {
            char *end = NULL;
            unsigned long v = strtoul(argv[++i], &end, 10);
            if (!end || *end != '\0' || v == 0 || v > 16 * 1024 * 1024) {
                fprintf(stderr, "gps-clip-watch: invalid --max-bytes\n");
                return 2;
            }
            max_bytes = (size_t)v;
        } else if (strcmp(argv[i], "--transfer-timeout-ms") == 0 && i + 1 < argc) {
            char *end = NULL;
            unsigned long v = strtoul(argv[++i], &end, 10);
            if (!end || *end != '\0' || v < 50 || v > 120000) {
                fprintf(stderr, "gps-clip-watch: invalid --transfer-timeout-ms\n");
                return 2;
            }
            transfer_timeout_ms = (uint64_t)v;
        } else if (strcmp(argv[i], "--store-timeout-ms") == 0 && i + 1 < argc) {
            char *end = NULL;
            unsigned long v = strtoul(argv[++i], &end, 10);
            if (!end || *end != '\0' || v < 50 || v > 120000) {
                fprintf(stderr, "gps-clip-watch: invalid --store-timeout-ms\n");
                return 2;
            }
            store_timeout_ms = (uint64_t)v;
        } else {
            fprintf(stderr, "gps-clip-watch: unknown argument %s\n", argv[i]);
            return 2;
        }
    }

    if (!store_path || access(store_path, X_OK) != 0) {
        fprintf(stderr, "gps-clip-watch: --store must point to an executable\n");
        return 2;
    }
    if (wayland_fd < 0 && !wayland_display) {
        fprintf(stderr, "gps-clip-watch: --wayland-fd or --wayland-display is required\n");
        return 2;
    }

    struct sigaction sa = {0};
    sa.sa_handler = on_signal;
    sigemptyset(&sa.sa_mask);
    sigaction(SIGTERM, &sa, NULL);
    sigaction(SIGINT, &sa, NULL);
    signal(SIGPIPE, SIG_IGN);

    const char *event_log_path = getenv("GPS_CLIP_EVENT_LOG");
    if (event_log_path && event_log_path[0] != '\0') {
        g_event_log_fd = open(event_log_path, O_WRONLY | O_CREAT | O_APPEND | O_NOFOLLOW | O_CLOEXEC, 0600);
    }

    struct App app = {0};
    app.store_path = store_path;
    app.max_bytes = max_bytes;
    app.transfer_timeout_ms = transfer_timeout_ms;
    app.store_timeout_ms = store_timeout_ms;
    app.xfer.pipe_fd = -1;

    if (wayland_fd >= 0) {
        /* Strictly refuse path-based fallback when FD is used */
        unsetenv("WAYLAND_DISPLAY");
        unsetenv("WAYLAND_SOCKET");
        app.display = wl_display_connect_to_fd(wayland_fd);
    } else {
        app.display = wl_display_connect(wayland_display);
    }
    if (!app.display) {
        fprintf(stderr, "gps-clip-watch: failed to connect to Wayland display\n");
        return 1;
    }

    app.registry = wl_display_get_registry(app.display);
    wl_registry_add_listener(app.registry, &registry_listener, &app);
    if (wl_display_roundtrip(app.display) < 0) {
        fprintf(stderr, "gps-clip-watch: Wayland roundtrip failed\n");
        return 1;
    }

    if (!app.seat || (!app.ext_mgr && !app.wlr_mgr)) {
        fprintf(stderr, "gps-clip-watch: missing wl_seat or data_control_manager\n");
        return 1;
    }

    if (app.ext_mgr) {
        app.use_ext = true;
        app.ext_dev = ext_data_control_manager_v1_get_data_device(app.ext_mgr, app.seat);
        ext_data_control_device_v1_add_listener(app.ext_dev, &ext_dev_listener, &app);
    } else {
        app.use_ext = false;
        app.wlr_dev = zwlr_data_control_manager_v1_get_data_device(app.wlr_mgr, app.seat);
        zwlr_data_control_device_v1_add_listener(app.wlr_dev, &wlr_dev_listener, &app);
    }

    {
        char ready[512];
        size_t pos = 0;
        int n = snprintf(ready, sizeof(ready), "GPS_CLIP_WATCH_READY {\"invocation\":");
        if (n > 0) pos += (size_t)n;
        pos = json_buf_escaped(ready, sizeof(ready) - 1, pos, get_invocation());
        n = snprintf(ready + pos, sizeof(ready) - pos, ",\"protocol\":\"%s\"}\n",
                     app.use_ext ? "ext_data_control_v1" : "zwlr_data_control_manager_v1");
        if (n > 0 && pos + (size_t)n < sizeof(ready)) {
            pos += (size_t)n;
            emit_event_line(ready, pos);
        }
    }

    if (wl_display_roundtrip(app.display) < 0) {
        fprintf(stderr, "gps-clip-watch: initial selection roundtrip failed\n");
        return 1;
    }

    int wl_fd = wl_display_get_fd(app.display);
    int exit_code = 0;

    while (!g_stop_requested && !app.finished) {
        while (wl_display_prepare_read(app.display) != 0) {
            if (wl_display_dispatch_pending(app.display) < 0) {
                exit_code = 1;
                goto out;
            }
        }
        if (wl_display_flush(app.display) < 0 && errno != EAGAIN) {
            wl_display_cancel_read(app.display);
            exit_code = 1;
            goto out;
        }

        struct pollfd pfds[2];
        nfds_t nfds = 1;
        pfds[0].fd = wl_fd;
        pfds[0].events = POLLIN;
        pfds[0].revents = 0;
        int timeout_ms = -1;

        if (app.xfer.active) {
            pfds[1].fd = app.xfer.pipe_fd;
            pfds[1].events = POLLIN;
            pfds[1].revents = 0;
            nfds = 2;
            uint64_t elapsed = monotonic_ms() - app.xfer.started_ms;
            timeout_ms = (elapsed >= app.transfer_timeout_ms)
                             ? 0
                             : (int)(app.transfer_timeout_ms - elapsed);
        }

        int pr = poll(pfds, nfds, timeout_ms);
        if (pr < 0) {
            wl_display_cancel_read(app.display);
            if (errno == EINTR)
                continue;
            exit_code = 1;
            break;
        }

        if (pfds[0].revents & POLLIN) {
            if (wl_display_read_events(app.display) < 0) {
                exit_code = 1;
                break;
            }
        } else {
            wl_display_cancel_read(app.display);
            if (pfds[0].revents & (POLLERR | POLLHUP | POLLNVAL)) {
                exit_code = 1;
                break;
            }
        }

        if (wl_display_dispatch_pending(app.display) < 0) {
            exit_code = 1;
            break;
        }

        if (app.xfer.active) {
            bool done = false;
            if (nfds == 2 && (pfds[1].revents & (POLLIN | POLLHUP | POLLERR))) {
                for (;;) {
                    if (app.xfer.len > app.max_bytes) {
                        done = true;
                        break;
                    }
                    if (app.xfer.len == app.xfer.cap) {
                        size_t new_cap = app.xfer.cap * 2;
                        if (new_cap > app.max_bytes + 2)
                            new_cap = app.max_bytes + 2;
                        if (new_cap <= app.xfer.cap)
                            new_cap = app.xfer.cap + 4096;
                        uint8_t *nb = realloc(app.xfer.buf, new_cap);
                        if (!nb) {
                            app.xfer.len = app.max_bytes + 1;
                            done = true;
                            break;
                        }
                        app.xfer.buf = nb;
                        app.xfer.cap = new_cap;
                    }
                    ssize_t r = read(app.xfer.pipe_fd, app.xfer.buf + app.xfer.len,
                                     app.xfer.cap - app.xfer.len);
                    if (r > 0) {
                        app.xfer.len += (size_t)r;
                        if (app.xfer.len > app.max_bytes) {
                            done = true;
                            break;
                        }
                    } else if (r == 0) {
                        done = true;
                        break;
                    } else {
                        if (errno == EAGAIN || errno == EWOULDBLOCK)
                            break;
                        if (errno == EINTR)
                            continue;
                        done = true;
                        break;
                    }
                }
            } else if ((monotonic_ms() - app.xfer.started_ms) >= app.transfer_timeout_ms) {
                /* Source hung without closing pipe */
                emit_event(app.xfer.offer_seq, "rejected_transfer_timeout",
                           app.xfer.n_mimes, false, 0);
                transfer_reset(&app.xfer);
                if (app.pending_offer) {
                    struct Offer *next = app.pending_offer;
                    uint64_t next_seq = app.pending_offer_seq;
                    app.pending_offer = NULL;
                    app.pending_offer_seq = 0;
                    start_offer_transfer(&app, next, next_seq);
                }
                continue;
            }
            if (done) {
                finish_active_transfer(&app);
            }
        }
    }

out:
    if (app.pending_offer)
        offer_free(app.pending_offer);
    if (app.current_offer)
        offer_free(app.current_offer);
    transfer_reset(&app.xfer);
    if (app.ext_dev)
        ext_data_control_device_v1_destroy(app.ext_dev);
    if (app.wlr_dev)
        zwlr_data_control_device_v1_destroy(app.wlr_dev);
    if (app.ext_mgr)
        ext_data_control_manager_v1_destroy(app.ext_mgr);
    if (app.wlr_mgr)
        zwlr_data_control_manager_v1_destroy(app.wlr_mgr);
    if (app.seat)
        wl_seat_destroy(app.seat);
    if (app.registry)
        wl_registry_destroy(app.registry);
    wl_display_disconnect(app.display);
    if (g_event_log_fd >= 0)
        close(g_event_log_fd);
    return exit_code;
}
