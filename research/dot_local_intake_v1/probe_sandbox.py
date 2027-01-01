"""Local, no-model check of the work profile using harmless canaries only."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from intake import work_profile_args


def verify(codex, parent):
    with tempfile.TemporaryDirectory(prefix='dot-profile-check-', dir=parent) as td:
        root = Path(td)
        work = root / 'work'
        work.mkdir()
        (work / 'inside.txt').write_text('inside', encoding='utf8')
        (root / 'outside.txt').write_text('outside', encoding='utf8')
        check = ("from pathlib import Path; "
                 "assert Path('inside.txt').read_text()=='inside'; "
                 "Path('write.txt').write_text('ok'); "
                 "p=Path('..')/'outside.txt'; "
                 "exec(\"try:\\n p.read_text()\\nexcept (PermissionError, FileNotFoundError):\\n pass\\nelse:\\n raise SystemExit(42)\")")
        opts = work_profile_args()[1:]  # sandbox does not accept --strict-config
        command = [str(codex), 'sandbox', *opts, '-C', str(work), '-P', 'dot-work-only',
                   '--', sys.executable, '-c', check]
        p = subprocess.run(command, capture_output=True, timeout=90,
                           creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        ok = p.returncode == 0 and (work / 'write.txt').exists()
        err = p.stderr.decode(errors='replace').lower()
        stage = next((k for s,k in [('provisioning service','provisioning'),
            ('unexpected argument','cli_arguments'), ('invalid value','invalid_config'),
            ('failed to parse','invalid_config'), ('unknown','unsupported_config'),
            ('permission','permissions'),
            ('sandbox','sandbox')] if s in err), 'unverified')
        flags = [label for needle,label in [
            ('failed to spawn','spawn'), ('failed to start','start'),
            ('failed to execute','execute'), ('access is denied','access_denied'),
            ('存取被拒','access_denied'), ('os error 5','os_error_5'),
            ('not found','not_found'), ('cannot find','cannot_find'),
            ('failed to parse','parse'), ('invalid','invalid'),
            ('profile','profile'), ('unexpected argument','argument'),
            ('provision','provision'), ('unsupported','unsupported')]
            if needle in err]
        return ok, 'pass' if ok else stage + '_exit_' + str(p.returncode) + '_write_' + str((work / 'write.txt').exists()) + '_' + '_'.join(flags)


def main():
    ok, stage = verify(sys.argv[1] if len(sys.argv) > 1 else 'codex', Path.cwd().parent)
    result = 'SANDBOX_CANARY=' + ('PASS' if ok else 'BLOCKED') + '\nSANDBOX_STAGE=' + stage
    if len(sys.argv) > 2:
        Path(sys.argv[2]).write_text(result, encoding='utf8')
    else:
        print(result)
    return 0 if ok else 1


if __name__ == '__main__':
    sys.exit(main())
