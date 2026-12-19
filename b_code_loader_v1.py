"""Bounded B-only compiled-code cache. Every execution has fresh globals."""
import hashlib
import sys
import threading
import types
from collections import OrderedDict
from pathlib import Path

_ROOT = Path(__file__).resolve().parent
_ALLOWED = frozenset(_ROOT / name for name in (
    'fugle_b_live_runner_v2_p1_final.py', 'fugle_b_engine_v2_p1.py',
    'run_strong_x_frozen_trend_live_auditor_v4.py',
    'audit_strong_4day_frozen_early_abc_buy_2026_v1.py', 'f13_incremental_state.py',
))
_cache = OrderedDict()
_lock = threading.RLock()
_missing = object()


def load_b_code(path, run_name):
    """Execute current source as a fresh module, returning runpy-style globals.

    Only code objects are cached. The lock also protects temporary module
    registration during execution (needed by dataclasses with postponed types).
    """
    path = Path(path).resolve()
    if path not in _ALLOWED:
        raise ValueError(f'Not an allowed B source: {path}')
    with _lock:
        source = path.read_bytes()  # digest the actual bytes, including same-mtime edits
        digest = hashlib.sha256(source).digest()
        key = (path, digest)
        code = _cache.get(key)
        if code is None:
            code = compile(source, str(path), 'exec', dont_inherit=True)
            for old in list(_cache):
                if old[0] == path:
                    del _cache[old]
            _cache[key] = code
            while len(_cache) > len(_ALLOWED):
                _cache.popitem(last=False)
        else:
            _cache.move_to_end(key)
        module = types.ModuleType(run_name)
        ns = module.__dict__
        ns.update(__file__=str(path), __package__=run_name.rpartition('.')[0],
                  __loader__=None, __spec__=None, __cached__=None)
        previous = sys.modules.get(run_name, _missing)
        sys.modules[run_name] = module
        try:
            exec(code, ns)
            return ns.copy()
        finally:
            if previous is _missing:
                sys.modules.pop(run_name, None)
            else:
                sys.modules[run_name] = previous
