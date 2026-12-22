"""Reserve Chromium's inherited DevTools pipes in a fresh single-threaded child."""

import os
import sys


if __name__ == "__main__":
    incoming, outgoing = map(int, sys.argv[1:3])
    os.dup2(incoming, 3, inheritable=True)
    os.dup2(outgoing, 4, inheritable=True)
    for fd in (incoming, outgoing):
        if fd > 4:
            os.close(fd)
    os.execv(sys.argv[3], sys.argv[3:])
