# -*- coding: utf-8 -*-
"""One-shot repair: flatten already converted character packages in place.

Thin wrapper over run_character_conversion.flatten_package so the flattening
rules live in exactly one place.

    python flatten_package.py [catalog_asset_library ...]

Result layout:  <library>/<character_id>/<story_id>/<file>
"""
import sys
from pathlib import Path

from run_character_conversion import CHARACTER_ID_RE, flatten_package


def main(argv):
    roots = [Path(a) for a in argv[1:]] or [Path('catalog_asset_library')]
    for root in roots:
        if not root.is_dir():
            print(f'[skip] {root}')
            continue
        for pkg in sorted(p for p in root.iterdir() if p.is_dir() and CHARACTER_ID_RE.match(p.name)):
            stats = flatten_package(pkg)
            print(f'[FLAT] {pkg.name}: moved={stats["moved"]} bin={stats["bins"]} '
                  f'json={stats["json"]} rmdir={stats["dirs"]}')
    return 0


if __name__ == '__main__':
    raise SystemExit(main(sys.argv))
