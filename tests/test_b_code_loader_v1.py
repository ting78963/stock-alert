import concurrent.futures
import dataclasses
import gc
import runpy
import tempfile
import unittest
import weakref
from pathlib import Path
from unittest.mock import patch

import b_code_loader_v1 as loader


class CodeLoaderTests(unittest.TestCase):
    def test_real_modules_have_independent_globals(self):
        for path in loader._ALLOWED:
            with self.subTest(path=path.name):
                a = loader.load_b_code(path, '__test_b__')
                b = loader.load_b_code(path, '__test_b__')
                ref = runpy.run_path(str(path), run_name='__test_b__')
                self.assertEqual(a['__file__'], ref['__file__'])
                for name in ('Runner', 'FastAttackState', 'load_attack_engine', 'abc'):
                    if name in a and name in b:
                        self.assertIsNot(a[name], b[name])
                        if hasattr(a[name], '__globals__'):
                            self.assertIsNot(a[name].__globals__, b[name].__globals__)
                if 'bind_attack_builder' in a:
                    fn = lambda: 1
                    a['bind_attack_builder'](fn)
                    self.assertIs(a['bind_attack_builder'].__globals__['BUILD_ATTACK'], fn)
                    self.assertIsNone(b['bind_attack_builder'].__globals__['BUILD_ATTACK'])

    def test_version_failure_retry_and_allowlist(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp, 'module.py').resolve()
            p.write_text('value = 1\n', encoding='utf8')
            with patch.object(loader, '_ALLOWED', frozenset((p,))):
                self.assertEqual(loader.load_b_code(p, '__test_b__')['value'], 1)
                p.write_text('value = 2\n', encoding='utf8')
                self.assertEqual(loader.load_b_code(p, '__test_b__')['value'], 2)
                p.write_text('raise ValueError("failed")\n', encoding='utf8')
                with self.assertRaises(ValueError):
                    loader.load_b_code(p, '__test_b__')
                p.write_text('value = 3\n', encoding='utf8')
                self.assertEqual(loader.load_b_code(p, '__test_b__')['value'], 3)
            with self.assertRaises(ValueError):
                loader.load_b_code(p, '__test_b__')

    def test_parallel_f13_isolation_and_release(self):
        p = loader._ROOT / 'f13_incremental_state.py'
        def load(_):
            ns = loader.load_b_code(p, '__parallel_b__')
            ns['bind_attack_builder'](object())
            return ns['FastAttackState'], ns['bind_attack_builder']
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(load, range(32)))
        self.assertEqual(len({id(c) for c, _ in results}), 32)
        self.assertEqual(len({id(f.__globals__['BUILD_ATTACK']) for _, f in results}), 32)
        refs = [weakref.ref(c) for c, _ in results]
        del results
        gc.collect()
        self.assertTrue(all(r() is None for r in refs))

    def test_pure_core_classification_equivalence(self):
        p = loader._ROOT / 'fugle_b_engine_v2_p1.py'
        old = runpy.run_path(str(p), run_name='__test_old__')
        new = loader.load_b_code(p, '__test_new__')
        for vr in (0.0, 0.49, 0.5, 1.4, float('nan')):
            for gain in (2.9, 3, 4.99, 5, 5.99, 6):
                self.assertEqual(old['abc'](vr, gain), new['abc'](vr, gain))

    def test_incremental_p1_signal_equivalence(self):
        import pandas as pd
        path = loader._ROOT / 'f13_incremental_state.py'
        old = runpy.run_path(str(path), run_name='__old_f13__')['FastP1State']()
        new = loader.load_b_code(path, '__new_f13__')['FastP1State']()
        rows = []
        for minute in range(9 * 60, 9 * 60 + 30):
            t = f'{minute // 60:02}:{minute % 60:02}:00'
            close = {11: 100.1, 15: 100.4, 20: 100.3, 25: 100.6,
                     26: 100.8, 27: 101.0}.get(minute % 60, 99.0 if minute <= 550 else 100.2)
            high = 100.0 if minute == 540 else close + 0.1
            rows.append(dict(time_str=t, minute_abs=float(minute), open=close,
                             high=high, low=close-0.1, close=close, volume=100))
        frame = pd.DataFrame(rows)
        old.initialize_after_0910(frame)
        new.initialize_after_0910(frame)
        for _, row in frame[frame.time_str > '09:10:00'].iterrows():
            old.step(row)
            new.step(row)
            self.assertEqual(dataclasses.asdict(old), dataclasses.asdict(new))
            self.assertEqual(old.result(), new.result())
        self.assertEqual(new.result()['status'], 'P1_FRONTIER')


if __name__ == '__main__':
    unittest.main()
