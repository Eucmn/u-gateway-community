"""The worker only needs whole-file exclusive locks, with optional nonblocking acquisition."""
import os
if os.name != 'nt':
    from fcntl import LOCK_EX, LOCK_NB, LOCK_SH, LOCK_UN, flock
else:
    import errno
    import msvcrt
    import time

    LOCK_EX, LOCK_SH, LOCK_NB, LOCK_UN = 2, 1, 4, 8

    def flock(file, op):
        fd = file if isinstance(file, int) else file.fileno()
        old = os.lseek(fd, 0, os.SEEK_CUR)
        try:
            os.lseek(fd, 0, os.SEEK_SET)
            if op & LOCK_UN:
                return msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
            while True:
                try:
                    return msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    if exc.errno not in (errno.EACCES, errno.EDEADLK):
                        raise
                    if op & LOCK_NB:
                        raise BlockingIOError("File in use") from exc
                    time.sleep(0.05)
        finally:
            os.lseek(fd, old, os.SEEK_SET)
