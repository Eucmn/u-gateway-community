#!/usr/bin/env python3
"""Deterministically build releases/V1.0.html from index.html.

index.html is the only source of truth. The script does not touch server
version routing or school_versions.json.
"""
import argparse
import grp
import hashlib
import json
import os
from pathlib import Path


def _roots():
    here = Path(__file__).resolve().parent
    if here.parent.name == 'outputs':
        return here.parent.parent / 'code' / 'V1.0' / here.name, here
    return here, here.parents[2] / 'outputs' / here.name


def _write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.is_file() and path.read_bytes() == data:
        return False
    tmp = path.with_name(path.name + '.tmp')
    with open(tmp, 'wb') as handle:
        handle.write(data)
    os.chmod(tmp, 0o640)
    try:
        os.chown(tmp, -1, grp.getgrnam('huyou-school').gr_gid)
    except (KeyError, PermissionError, OSError):
        pass
    os.replace(tmp, path)
    return True


def _targets(code, output):
    paths = [output / 'index.html', output / 'releases' / 'V1.0.html',
             code / 'releases' / 'V1.0.html']
    seen = set()
    result = []
    for path in paths:
        key = str(path.resolve()) if path.exists() or path.is_symlink() else str(path)
        if key in seen:
            continue
        seen.add(key)
        result.append(path)
    return result


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--check', action='store_true')
    parser.add_argument('--code-root', default='')
    parser.add_argument('--output-root', default='')
    args = parser.parse_args()
    guessed_code, guessed_output = _roots()
    code = Path(args.code_root).resolve() if args.code_root else guessed_code
    output = Path(args.output_root).resolve() if args.output_root else guessed_output
    source = code / 'index.html'
    if not source.is_file():
        raise SystemExit('缺少源文件：%s' % source)
    data = source.read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    targets = _targets(code, output)
    mismatched = [str(p) for p in targets if not p.is_file() or p.read_bytes() != data]
    if args.check:
        print(json.dumps({
            'ok': not mismatched,
            'source': str(source),
            'sha256': digest,
            'mismatched': mismatched,
        }, ensure_ascii=False, sort_keys=True))
        return 0 if not mismatched else 1
    changed = [str(p) for p in targets if _write(p, data)]
    print(json.dumps({
        'ok': True,
        'source': str(source),
        'sha256': digest,
        'targets': len(targets),
        'changed': changed,
    }, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())