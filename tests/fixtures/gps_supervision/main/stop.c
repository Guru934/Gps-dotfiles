/* Fast guest-only graceful stop request. systemd owns fallback termination. */
#define _GNU_SOURCE
#include <fcntl.h>
#include <poll.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/pidfd.h>
#include <sys/stat.h>
#include <unistd.h>

static int hex_id(const char *id)
{
    return id && strlen(id) == 32 && strspn(id, "0123456789abcdef") == 32;
}

static int read_record(const char *path, char *buffer, size_t size)
{
    FILE *stream = fopen(path, "r");
    if (!stream)
        return 0;
    const int read = fgets(buffer, size, stream) != NULL;
    fclose(stream);
    return read;
}

static int request_stop(const char *ticket, int main_pid, const char *invocation)
{
    char path[128], exe[128], group[512], main_group[512], suffix[64];
    snprintf(path, sizeof(path), "/proc/%d/exe", main_pid);
    ssize_t count = readlink(path, exe, sizeof(exe) - 1);
    if (count < 0)
        return 0;  /* Main has already exited. */
    exe[count] = '\0';
    if (strcmp(exe, "/usr/bin/quickshell"))
        return 0;  /* Startup wrapper never reached the real config. */

    snprintf(path, sizeof(path), "/proc/%d/cgroup", main_pid);
    snprintf(suffix, sizeof(suffix), "/gps-main@%s.service\n", ticket);
    if (!read_record("/proc/self/cgroup", group, sizeof(group)) ||
        !read_record(path, main_group, sizeof(main_group)) || strcmp(group, main_group) ||
        strlen(group) <= strlen(suffix) ||
        strcmp(group + strlen(group) - strlen(suffix), suffix))
        return 1;

    snprintf(path, sizeof(path), "/run/user/4242/gps-main-stop-%s", invocation);
    int marker = open(path, O_WRONLY | O_NOFOLLOW | O_NONBLOCK | O_CLOEXEC);
    if (marker < 0)
        return 1;
    struct stat st;
    int written = !fstat(marker, &st) && S_ISREG(st.st_mode) &&
        st.st_uid == getuid() && (st.st_mode & 0777) == 0600 && st.st_nlink == 1 &&
        write(marker, "stop\n", 5) == 5;
    close(marker);
    if (!written)
        return 1;
    printf("GPS_MAIN_NATIVE_STOP_REQUEST %d\n", main_pid);
    return 0;
}

int main(int argc, char **argv)
{
    char boot[4096];
    const char *invocation = getenv("INVOCATION_ID");
    const char *main_pid = getenv("MAINPID");
    if (argc != 2 || getuid() != 4242 || !hex_id(argv[1]) || !hex_id(invocation) ||
        !read_record("/proc/cmdline", boot, sizeof(boot)) ||
        !strstr(boot, " gps_supervision_fixture=1 "))
        return 1;
    if (!main_pid)
        return 0;
    char *end;
    long value = strtol(main_pid, &end, 10);
    if (*end || value <= 1 || value > 2147483647L)
        return 1;

    int fd = pidfd_open((int)value, 0);
    if (fd < 0)
        return 0;
    int result = request_stop(argv[1], (int)value, invocation);
    if (!result) {
        struct pollfd process = {.fd = fd, .events = POLLIN};
        poll(&process, 1, 1800);
    }
    close(fd);
    return result;
}
