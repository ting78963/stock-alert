"""Cross-platform process-held lock for private relay spools."""
from contextlib import contextmanager
import os

@contextmanager
def exclusive(root):
    # OS-held byte lock releases on exit/crash; lock file itself stays.
    path=root/"relay.lock"
    if path.is_symlink():raise ValueError("invalid local lock")
    with path.open("a+b") as f:
        if f.seek(0,2)==0:
            f.write(b"0");f.flush()
        f.seek(0)
        if os.name=="nt":
            import msvcrt
            msvcrt.locking(f.fileno(),msvcrt.LK_NBLCK,1)
        else:
            import fcntl
            fcntl.flock(f.fileno(),fcntl.LOCK_EX|fcntl.LOCK_NB)
        try:
            yield
        finally:
            f.seek(0)
            if os.name=="nt":msvcrt.locking(f.fileno(),msvcrt.LK_UNLCK,1)
            else:fcntl.flock(f.fileno(),fcntl.LOCK_UN)
