"""Install the local Cordis host plugin in existing DSH profiles without touching the checkout."""
import argparse
import os
import re
from pathlib import Path
from uuid import uuid4

PLUGIN = 'workbuddy-low-balance'


def replace_file(path, data):
    temp = path.with_name(f'{path.name}.{uuid4().hex}.tmp')
    try:
        with temp.open('xb') as stream:
            temp.chmod(0o600)
            stream.write(data)
        if path.exists():
            backup = path.with_name(f'{path.name}.{uuid4().hex}.bak')
            with backup.open('xb') as stream:
                backup.chmod(0o600)
                stream.write(path.read_bytes())
            print('Backup', backup)
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def install(profile):
    patch = profile / 'cordis.patch.yml'
    raw = patch.read_bytes()
    content = raw.decode('utf-8-sig')
    module = PLUGIN + '.mjs'
    target = profile / module
    if not re.search(r'^- (insert:|id:)', content, re.M):
        raise ValueError(f'Expected a profile patch list in {patch}')
    registered = re.findall(r'^\s*- id: workbuddy-low-balance\s*$', content, re.M)
    if PLUGIN in content and (len(registered) != 1 or f'name: ./{module}' not in content):
        raise ValueError(f'Conflicting plugin declaration in {patch}')
    data = Path(__file__).with_name(module).read_bytes()
    if not target.exists() or target.read_bytes() != data:
        replace_file(target, data)
    if not registered:
        newline = b'\r\n' if b'\r\n' in raw else b'\n'
        addition = newline.join([b'- insert:', f'    - id: {PLUGIN}'.encode(), f'      name: ./{module}'.encode(), b''])
        if patch.read_bytes() != raw:
            raise RuntimeError(f'Profile changed while installing: {patch}')
        replace_file(patch, raw + (b'' if raw.endswith(b'\n') else newline) + addition)
    print('Installed', target)


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('profiles', nargs='+', choices=['web', 'acp', 'headless'])
    parser.add_argument('--home', type=Path, default=Path(os.environ.get('DSH_HOME') or Path.home() / '.dsh'))
    args = parser.parse_args()
    for name in args.profiles:
        install(args.home / 'profiles' / name)
