"""Offline B lifecycle replay. Arguments: checkout root, private events JSON.

Events are sorted [UTC timestamp, B START / B RETIRE / F14 DONE message] pairs.
REST, keys and LINE are replaced; startup completions are inferred from DONE.
Run each checkout in a separate process. Never commit the private event file.
This measures a partial B workload, not a full Worker or real LINE delivery.
"""
import atexit, contextlib, gc, io, json, os, runpy, sys, tempfile, threading, time, weakref
import sqlalchemy  # initialize platform metadata before forbidding subprocesses
from datetime import datetime, timedelta
from pathlib import Path

root = Path(sys.argv[1]).resolve()
events = json.loads(Path(sys.argv[2]).read_text(encoding='utf8'))
def deny(event, args):
    if event in ('socket.connect', 'socket.sendto', 'socket.getaddrinfo', 'subprocess.Popen', 'os.system'):
        raise RuntimeError('offline replay blocked ' + event)
sys.addaudithook(deny)
sys.path.insert(0, str(root))
log = io.StringIO()
success = False
atexit.register(lambda: print('REPLAY FAILURE:', log.getvalue()[-600:], file=sys.stderr) if not success else None)
with tempfile.TemporaryDirectory() as tmp, contextlib.redirect_stdout(log):
    os.environ.update(HOME=tmp, PRODUCTION_STATE_DIR=tmp, TREND_LINE_SEND='0', AI_MARKET_TOPIC_ENABLED='0')
    import production_worker_v2_shared_ws as w
    w.b_time_expired = lambda: False
    original = w.runner_module
    startup = False
    def runner_module():
        m = original()
        R = m['Runner']
        ns = R.__init__.__globals__
        def offline(loader):
            def wrapped(path, *args, **kwargs):
                d = loader(path, *args, **kwargs)
                if Path(path).name == 'fugle_b_engine_v2_p1.py':
                    d.update(find_key=lambda: (None, None), fetch_prev=lambda *_: (None, 1, 1))
                return d
            return wrapped
        if 'load_b_code' in ns:
            ns['load_b_code'] = offline(ns['load_b_code'])
        else:
            import types
            ns['runpy'] = types.SimpleNamespace(run_path=offline(runpy.run_path))
        R.rest_reconcile = lambda r, _: (setattr(r, 'retired', True), r.on_line_sent(None, None, {})) if startup else None
        return m
    w.runner_module = runner_module
    threads = []
    base = threading.Thread
    def record(*a, **kw):
        x = base(*a, **kw); threads.append(x); return x
    threading.Thread = record
    seen, done, line, refs = set(), set(), set(), []
    peak = 0
    start, cpu = time.perf_counter(), time.process_time()
    for ts, msg in events:
        startup = False
        k = msg.split('] ')[1].split()[0]
        day, sid = k.split('|')
        clock = (datetime.fromisoformat(ts[:19]) + timedelta(hours=8)).strftime('%H:%M:%S')
        p = dict(date=day, stock_id=sid, discovered_at=clock)
        if msg.startswith('[B START]'):
            assert k not in seen and w.launch_b(p)['launched']
            seen.add(k); refs.append(weakref.ref(w._runners[k]))
            assert w.launch_b(p)['duplicate']
            if len(w._runners) == 123:
                for attr in ('rows', 'm', 'f13mod', '_dirty_minutes', 'lock'):
                    assert len({id(getattr(r, attr)) for r in w._runners.values()}) == 123
            peak = max(peak, len(w._runners))
        elif msg.startswith('[F14 DONE]'):
            assert k not in done
            done.add(k)
            if k not in seen:
                startup = True
                assert w.launch_b(p)['line_completed_during_startup']
                assert w.launch_b(p)['already_done']
            else:
                assert k in w._runners
        else:
            assert msg.startswith('[B RETIRE]') and k in w._runners
            if 'reason=line;' in msg:
                assert k in done
                line.add(k); w._runners[k].on_line_sent(None, None, {})
                assert w.launch_b(p)['already_done']
            else:
                assert 'reason=13:31;' in msg
                w.retire_runner(k, w._runners[k], reason='13:31')
    for x in threads:
        x.join(2); assert not x.is_alive()
    gc.collect()
    assert not (w._queues or w._launching or w._runners) and done & seen == line
    assert (len(seen), len(done), len(line), peak) == (138, 27, 15, 123)
    assert w._f14_done == done and not any(x() for x in refs)
    elapsed = time.perf_counter()-start; cpu = time.process_time()-cpu
    if sys.platform == 'win32':
        import ctypes
        from ctypes import wintypes
        class Counters(ctypes.Structure):
            _fields_ = [('cb', wintypes.DWORD), ('PageFaultCount', wintypes.DWORD)] + [(n, ctypes.c_size_t) for n in ('PeakWorkingSetSize','WorkingSetSize','QuotaPeakPagedPoolUsage','QuotaPagedPoolUsage','QuotaPeakNonPagedPoolUsage','QuotaNonPagedPoolUsage','PagefileUsage','PeakPagefileUsage')]
        c = Counters(); c.cb = ctypes.sizeof(c)
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)
        psapi = ctypes.WinDLL('psapi', use_last_error=True)
        kernel.GetCurrentProcess.restype = wintypes.HANDLE
        psapi.GetProcessMemoryInfo.argtypes = [wintypes.HANDLE, ctypes.POINTER(Counters), wintypes.DWORD]
        if not psapi.GetProcessMemoryInfo(kernel.GetCurrentProcess(), ctypes.byref(c), c.cb):
            raise ctypes.WinError(ctypes.get_last_error())
        rss = c.PeakWorkingSetSize / 1048576
    else:
        import resource
        rss = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
success = True
print(json.dumps(dict(start=len(seen), done=len(done), line=len(line), peak_active=peak,
                      threads=len(threads), released=True, rss_mib=round(rss,2),
                      cpu_seconds=round(cpu,3), wall_seconds=round(elapsed,3))))
