# -*- coding: utf-8 -*-
"""Verify the patched download path end-to-end."""
import sys, time
from pathlib import Path
ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / 'core'))
import net_fetch
import catalog_downloader as cd
import catalog_asset_tool as cat

print('net_fetch:', net_fetch.describe(), 'browser_tls=', net_fetch.have_browser_tls())

# 1) catalog
tmp_dest = Path('_verify_catalog_13254.bin')
t0 = time.time()
info = cat.download_catalog(
    'https://api.abyss-prod-r18.dotabyss.dmmgames.com/resources/webgl/r18/aas/13254/aa/catalog_1.bin',
    tmp_dest)
print('catalog:', info, f'{time.time()-t0:.1f}s')
print('net_fetch after:', net_fetch.describe())

# 2) bundles through the real download_one
base = 'https://api.abyss-prod-r18.dotabyss.dmmgames.com/resources/webgl/r18/aas/13254/aa/'
names = cat.extract_bundle_names(tmp_dest)
print('bundles in new catalog:', len(names))
old_names = set(cd.extract_bundle_names(cd.DEFAULT_CATALOG))
print('old catalog bundles:', len(old_names))
print('new-only:', len(set(names) - old_names), 'removed:', len(old_names - set(names)))

out = Path('_verify_bundles'); out.mkdir(exist_ok=True)
t0 = time.time()
for n in names[:3]:
    dst = out / n
    st = cd.download_one(cat.make_url(n, base), dst)
    print(f'  {st:20s} {dst.stat().st_size if dst.exists() else 0:>9d}B {n[:60]}')
print(f'{time.time()-t0:.1f}s')
