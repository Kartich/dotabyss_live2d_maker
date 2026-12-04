# -*- coding: utf-8 -*-
"""找出播放器没有的剧情 NPC 立绘，按人物编号独立导出（只留合成立绘）。

判定依据：
  - Catalog 里带 `stand_helper`（r18-only-charastand/.../sub_charastand<ID>.prefab）的
    就是「剧情 NPC 立绘」——主角走的是 charastand（main/skin），NPC 走 sub。
  - 播放器 data/chara/<ID> 不存在 或 该目录里的 body.png 全透明（占位）→ 需要导出。
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
from pathlib import Path

CORE = Path(__file__).resolve().parent.parent / 'core'
ROOT = CORE.parent
sys.path.insert(0, str(CORE))

import catalog_asset_tool as cat
import catalog_probe as cp

DEFAULT_CATALOG = ROOT / 'catalog_1.bin'
DEFAULT_LIBRARY = ROOT / 'catalog_asset_library'
DEFAULT_RAW = ROOT / 'raw_bundles'
PLAYER_CHARA = Path('C:/Users/Administrator/Desktop/像素深渊离线V1.1.1/data/chara')


def npc_ids(records) -> dict[str, list[str]]:
    """扫 stand_helper bundle，得到 {人物ID: [bundle 名]}。"""
    out: dict[str, list[str]] = {}
    for rec in records:
        name = rec.get('name', '')
        if 'charastand' not in name.lower():
            continue
        if '_sub_' not in name and 'sub_charastand' not in name:
            continue
        match = re.search(r'charastand(\d{9})', name, re.I)
        if not match:
            continue
        out.setdefault(match.group(1), []).append(name)
    return out


def exported_in_player(player: Path) -> set[str]:
    """播放器里已经有真实立绘的人物 ID（有目录且 body 非全透明）。"""
    have: set[str] = set()
    if not player.is_dir():
        return have
    for d in player.iterdir():
        if not d.is_dir():
            continue
        m = re.fullmatch(r'(\d{9})[gx]?', d.name)
        if not m:
            continue
        cid = m.group(1)
        if cid in have:
            continue
        png = None
        for f in d.iterdir():
            if f.suffix.lower() == '.png':
                png = f
                break
        if png is None:
            continue
        try:
            from PIL import Image
            im = Image.open(png).convert('RGBA')
            hist = im.getchannel('A').histogram()
            opaque = sum(hist[200:])
            if opaque > 1000:
                have.add(cid)
        except Exception:
            have.add(cid)
    return have


def run_one(cid: str, catalog: Path, library: Path, raw: Path, base_url: str,
            workers: int) -> bool:
    """下到 raw_bundles 根（与 GUI 的独立人物提取完全一致），再转换。

    不要给单个 NPC 建 staging 目录：Bundle 必须落在 raw_bundles 根目录，
    因为缓存迁移会把 staging 里的文件搬走并删掉源文件，之后 UnityPy.load
    拿到空环境，看起来像「prefab 没有图像层」。
    """
    cmd = [sys.executable, str(CORE / 'catalog_asset_tool.py'),
           '--catalog', str(catalog),
           '--base-url', base_url,
           '--character-id', cid,
           '--output', str(raw),
           '--export-root', str(library),
           '--workers', str(workers)]
    print(f'\n=== [{cid}] 下载 + 解析 ===', flush=True)
    if subprocess.call(cmd) != 0:
        print(f'[{cid}] 下载失败', flush=True)
        return False
    manifest = raw / '.dot_runtime' / f'manifest_character_{cid}.json'
    if not manifest.is_file():
        print(f'[{cid}] 没有生成 manifest', flush=True)
        return False
    conv = [sys.executable, str(CORE / 'run_character_conversion.py'),
            '--manifest', str(manifest),
            '--raw-dir', str(raw),
            '--output-root', str(library),
            '--base-url', base_url,
            '--workers', str(workers),
            '--red-green-max', '48',
            '--red-blue-max', '25']
    print(f'=== [{cid}] 合成 + 压平 ===', flush=True)
    return subprocess.call(conv) == 0


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description='导出播放器缺失的剧情 NPC 立绘')
    ap.add_argument('--catalog', default=str(DEFAULT_CATALOG))
    ap.add_argument('--library', default=str(DEFAULT_LIBRARY))
    ap.add_argument('--raw', default=str(DEFAULT_RAW))
    ap.add_argument('--player', default=str(PLAYER_CHARA))
    ap.add_argument('--base-url', default='')
    ap.add_argument('--workers', type=int, default=16)
    ap.add_argument('--cis', default='', help='只处理这些人物 ID（逗号分隔）')
    ap.add_argument('--dry-run', action='store_true')
    args = ap.parse_args(argv)

    catalog = Path(args.catalog)
    records = cat.build_catalog_records(catalog, ROOT / '.runtime')
    npcs = npc_ids(records)
    have = exported_in_player(Path(args.player))
    all_missing = sorted(c for c in npcs if c not in have)
    missing = all_missing
    if args.cis:
        wanted = {c.strip() for c in args.cis.split(',') if c.strip()}
        missing = [c for c in missing if c in wanted]

    print(f'[SCAN] Catalog NPC 立绘人物={len(npcs)}；播放器已有={len(npcs) - len(all_missing)}；'
          f'待导出={len(all_missing)}' + (f'（本次只处理 {len(missing)} 个）' if args.cis else ''))
    for cid in missing:
        print(f'    {cid}  bundles={len(npcs[cid])}')
    if args.dry_run or not missing:
        return 0

    base_url = args.base_url
    if not base_url:
        m = re.search(r'/aas/(\d+)/', str(catalog))
        version = m.group(1) if m else '14834'
        base_url = cp.catalog_url(version).rsplit('/', 1)[0] + '/'
    print(f'[BASE] {base_url}')

    ok_ids, bad_ids = [], []
    for cid in missing:
        try:
            (ok_ids if run_one(cid, catalog, Path(args.library), Path(args.raw),
                              base_url, args.workers) else bad_ids).append(cid)
        except Exception as exc:
            print(f'[{cid}] 异常：{exc}', flush=True)
            bad_ids.append(cid)
    print(f'\n[DONE] 成功={len(ok_ids)} 失败={len(bad_ids)}')
    if ok_ids:
        print('  成功:', ' '.join(ok_ids))
    if bad_ids:
        print('  失败:', ' '.join(bad_ids))
    return 0 if not bad_ids else 1


if __name__ == '__main__':
    sys.exit(main())
