#include <errno.h>

int __real_cg_kill_all(const char *path);

int __wrap_cg_kill_all(const char *path) {
    static int first = 1;
    int rc = __real_cg_kill_all(path);
    if (first && rc == 0) {
        /* The fallback signalled a member, but the group leader is still alive. */
        first = 0;
        errno = EIO;
        return -1;
    }
    return rc;
}
