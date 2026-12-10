from pathlib import Path

def has_headroom(reserve_mib=64, root=Path("/sys/fs/cgroup")):
    """Check container-wide usage, not only Python process RSS."""
    for usage,limit in ((root/"memory.current",root/"memory.max"),(root/"memory/memory.usage_in_bytes",root/"memory/memory.limit_in_bytes")):
        try:
            used=int(usage.read_text().strip())
            maximum=int(limit.read_text().strip())
            if used<0 or maximum<=0 or maximum>=2**60: continue
            return maximum-used>=reserve_mib*1024*1024
        except (OSError,ValueError):
            continue
    return False
