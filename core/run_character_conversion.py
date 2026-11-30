# -*- coding: utf-8 -*-
"""Turn downloaded character bundles into <library>/<character_id>/ packages.

Package layout (flat — no player-compatible wrapper directories):
    <library>/<character_id>/<cid>g_Normal.png      composited stand portraits
    <library>/<character_id>/thumb_xxx.png           story thumbnails
    <library>/<character_id>/<story_id>/*            every story asset, one level

Inside a story folder the files sit side by side — moc3, textures, motion3.json,
ogg, txt, story.json, model3.json — because the deep player tree
(audio/decoded/bgv/, textures/, motions/, moc/) only exists to feed the old
browser player. All JSON references are rewritten to bare filenames so the
package stays self-consistent. Loose ``*.bin`` dumps are never copied.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

from tool_paths import TOOL_DIR, script_path
import red_key

CHARACTER_ID_RE = re.compile(r'^\d{9}$')
# Story folders are 11-digit IDs (character ID + 2-digit chapter/scene suffix).
CHARACTER_STORY_RE = re.compile(r'^\d{11}$')

# Path prefixes a converted story may still carry; everything collapses to the
# bare filename in the flattened package.
REF_PREFIXES = ('audio/decoded/bgv/', 'audio/decoded/voice/', 'audio/decoded/bgm/',
                'audio/decoded/se/', 'audio/decoded/', 'audio/', 'textassets/',
                'moc/', 'textures/', 'motions/')

# Player-only leftovers that carry no value in a standalone package.
DROP_SUFFIXES = ('.bin',)
DROP_NAMES = ('index.json',)


def character_id_of(name: str) -> str:
    """Return the single character ID a bundle belongs to, or '' when ambiguous."""
    try:
        import catalog_asset_tool as catalog_tool
        ids = catalog_tool._character_ids(name)
    except Exception:
        return ''
    return ids[0] if len(ids) == 1 else ''


def _basename_ref(value: str) -> str:
    """Drop a player-only directory prefix; leave every other string untouched.

    Only strings that actually start with a known asset prefix are rewritten —
    dialogue titles like ``心动/害羞`` legitimately contain a slash and must
    survive verbatim.
    """
    text = str(value).replace('\\', '/')
    for prefix in REF_PREFIXES:
        if text.startswith(prefix):
            return text.rsplit('/', 1)[-1]
    return text


def _strip_root(node):
    """Drop absolute staging paths leaked from the converter run."""
    if isinstance(node, dict):
        return {k: ('' if k == 'root' and isinstance(v, str) else _strip_root(v)) for k, v in node.items()}
    if isinstance(node, list):
        return [_strip_root(v) for v in node]
    return node


def _flatten_refs(node, available=None):
    if isinstance(node, dict):
        return {k: ('' if k == 'root' and isinstance(v, str) else _flatten_refs(v, available))
                for k, v in node.items()}
    if isinstance(node, list):
        return [_flatten_refs(v, available) for v in node]
    if isinstance(node, str):
        base = _basename_ref(node)
        # Only collapse a reference when the target really sits beside the JSON;
        # shared-pool files keep their original path instead of dangling.
        if available is not None and base != node and base not in available:
            return node
        return base
    return node


def _rewrite_json(path: Path, available=None) -> bool:
    try:
        data = json.loads(path.read_text(encoding='utf-8-sig'))
    except Exception:
        return False
    path.write_text(json.dumps(_flatten_refs(data, available), ensure_ascii=False, indent=2), encoding='utf-8')
    return True


def apply_red_block_processing(output_root: Path, blue_max: int = 25, green_max: int = 48) -> tuple[int, int]:
    """Force red-block transparency on L2D model textures only.

    Targets come from each model3.json Textures list (bare filenames in the flat
    layout) plus any texture_*.png sitting next to a model file. The key colour
    is a red wedge: R>=250, G<=green_max, B<=blue_max — FF0000/FF0018/FF2D00.
    """
    try:
        from PIL import Image
    except ImportError as exc:
        raise RuntimeError('L2D 红色块处理需要 Pillow，请先安装 Pillow。') from exc

    blue_max = max(0, min(40, int(blue_max)))
    green_max = max(0, min(64, int(green_max)))
    targets = set()
    for model_json in output_root.rglob('*.model3.json'):
        try:
            model = json.loads(model_json.read_text(encoding='utf-8-sig'))
            refs = ((model.get('FileReferences') or {}).get('Textures')) or []
            for ref in refs:
                if not isinstance(ref, str) or not ref.strip():
                    continue
                candidate = model_json.parent / _basename_ref(ref)
                if candidate.is_file() and candidate.suffix.lower() == '.png':
                    targets.add(candidate.resolve())
        except Exception as exc:
            print(f'[WARN] 无法读取 L2D 模型贴图引用：{model_json}: {exc}', flush=True)
    for png in output_root.rglob('texture_*.png'):
        targets.add(png.resolve())

    changed_files = 0
    removed_pixels = 0
    failed_files = 0
    for path in sorted(targets):
        try:
            with Image.open(path) as source:
                img = source.convert('RGBA')
            img, removed = red_key.strip_red_block(img, g_max=green_max, b_max=blue_max)
            img.save(path, 'PNG')
            if removed:
                changed_files += 1
                removed_pixels += removed
        except Exception as exc:
            failed_files += 1
            print(f'[WARN] L2D 红色块处理失败：{path}: {exc}', flush=True)
    print(f'[L2D-RED-BLOCK] 检查贴图={len(targets)}，含目标像素文件={changed_files}，透明化像素={removed_pixels}，失败={failed_files}，判定={red_key.describe(green_max, blue_max)}；只处理 L2D 模型贴图。', flush=True)
    return changed_files, removed_pixels


def _copy_portraits(work: Path, out: Path) -> int:
    """Copy composited stand portraits (faces already merged) into the package root."""
    copied = 0
    stand_root = work / 'data' / 'chara'
    if not stand_root.exists():
        return 0
    for char_dir in stand_root.iterdir():
        if not char_dir.is_dir():
            continue
        for fpath in char_dir.iterdir():
            if not fpath.is_file():
                continue
            if fpath.suffix.lower() not in ('.png', '.webp', '.jpg', '.jpeg'):
                continue
            # body.png / faces/ / meta.json are converter internals, not deliverables.
            if fpath.name.lower() == 'body.png':
                continue
            out.mkdir(parents=True, exist_ok=True)
            target = out / fpath.name
            if not target.exists():
                shutil.copy2(fpath, target)
                copied += 1
    return copied


def _copy_story_payload(work: Path, out: Path) -> int:
    """Copy per-story payload flattened to <cid>/<story_id>/<filename>.

    Generic background/BGM/SE audio stays in the shared public pool; only the
    story-private payload (script, voice/BGV, Live2D, thumbnails) is exported.
    """
    allowed_roots = [
        work / 'data_r18_all' / 'stories', work / 'data_r18_all' / 'thumb',
        work / 'data' / 'stories', work / 'data' / 'thumb',
    ]
    copied = 0
    for src in allowed_roots:
        if not src.exists():
            continue
        for fpath in sorted(p for p in src.rglob('*') if p.is_file()):
            name = fpath.name.lower()
            if name in DROP_NAMES or name.endswith(DROP_SUFFIXES):
                continue
            low = fpath.as_posix().lower()
            if any(x in low for x in ('/bgm/', '/se/', '/voice', '/backgrounds/')):
                continue
            rel = fpath.relative_to(src)
            if 'thumb' in src.parts:
                target = out / fpath.name
            else:
                story_id = rel.parts[0] if len(rel.parts) > 1 else '_story'
                target = out / story_id / fpath.name
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                shutil.copy2(fpath, target)
                copied += 1
    return copied


def _drop_legacy_mirror(out: Path) -> int:
    """Remove previously exported raw-path trees under one character package."""
    removed = 0
    for junk in (out / 'Assets', out / 'story', out / 'thumb'):
        if junk.is_dir():
            removed += sum(1 for p in junk.rglob('*') if p.is_file())
            shutil.rmtree(junk, ignore_errors=True)
    for stray in out.glob('*.bin'):
        try:
            stray.unlink()
            removed += 1
        except OSError:
            pass
    return removed


def convert_character(character_id: str, bundle_paths: list[str], *, raw: Path, library_root: Path,
                      base_url: str, workers: int = 8, blue_max: int = 25, green_max: int = 48) -> int:
    if not bundle_paths:
        return 0
    out = library_root / character_id
    work = raw / '.dot_workspaces' / character_id
    if work.exists():
        shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True, exist_ok=True)
    temp = None
    try:
        with tempfile.NamedTemporaryFile('w', encoding='utf-8', suffix='.json', delete=False, dir=str(work)) as fh:
            json.dump({'bundles': [{'path': x} for x in bundle_paths]}, fh, ensure_ascii=False)
            temp = Path(fh.name)
        env = os.environ.copy()
        env['DOT_PROJECT_ROOT'] = str(work)
        env['DOT_CATALOG'] = str(TOOL_DIR / 'catalog_1.bin')
        env['PYTHONUTF8'] = '1'
        env['PYTHONIOENCODING'] = 'utf-8'
        env['PYTHONUNBUFFERED'] = '1'
        cmd = [sys.executable, str(script_path('run_pipeline.py')), '--manifest', str(temp),
               '--base-url', base_url, '--workers', str(max(1, min(64, int(workers))))]
        print(f'[CHARACTER CONVERSION] id={character_id} bundles={len(bundle_paths)} output={out}', flush=True)
        rc = subprocess.call(cmd, cwd=str(work), env=env)
        if rc != 0:
            return rc
        dropped = _drop_legacy_mirror(out)
        if dropped:
            print(f'[CHARACTER CLEANUP] {character_id}: 清掉旧版套壳 {dropped} 个文件', flush=True)
        portraits = _copy_portraits(work, out)
        story = _copy_story_payload(work, out)
        apply_red_block_processing(out, blue_max, green_max)
        # Flatten every JSON reference so the package needs no directory prefixes.
        rewritten = 0
        for story_dir in sorted(p for p in out.iterdir() if p.is_dir() and CHARACTER_STORY_RE.match(p.name)):
            available = {f.name for f in story_dir.iterdir() if f.is_file()}
            for jf in list(story_dir.glob('story.json')) + list(story_dir.glob('*.model3.json')):
                if _rewrite_json(jf, available):
                    rewritten += 1
        for pth in list(out.rglob('*.bin')):
            try:
                pth.unlink()
            except OSError:
                pass
        for folder in sorted((x for x in out.rglob('*') if x.is_dir()), key=lambda x: len(x.parts), reverse=True):
            try:
                if not any(folder.iterdir()):
                    folder.rmdir()
            except OSError:
                pass
        print(f'[CHARACTER OUTPUT] {character_id}: 立绘={portraits} 剧情文件={story} JSON重写={rewritten} -> {out}', flush=True)
        return 0
    finally:
        if temp is not None:
            try:
                temp.unlink()
            except OSError:
                pass
        # Staging tree only ever holds converted intermediates; drop it so a
        # second run never carries duplicate copies of the same payload.
        shutil.rmtree(work, ignore_errors=True)


def group_bundles(names, raw: Path, forced_character_id: str = '') -> tuple[dict[str, list[str]], list[str]]:
    groups: dict[str, list[str]] = {}
    skipped: list[str] = []
    for name in names:
        p = (raw / str(name)).resolve()
        if not (p.is_file() and p.suffix.lower() == '.bundle'):
            continue
        cid = forced_character_id or character_id_of(str(name))
        if cid and CHARACTER_ID_RE.match(cid):
            groups.setdefault(cid, []).append(str(p))
        else:
            skipped.append(str(name))
    return groups, skipped


def flatten_package(pkg: Path) -> dict:
    """Re-flatten an already converted package in place (idempotent repair)."""
    stats = {'moved': 0, 'bins': 0, 'json': 0, 'dirs': 0}
    story_root = pkg / 'story'
    if story_root.is_dir():
        for story_dir in sorted(p for p in story_root.iterdir() if p.is_dir()):
            dest = pkg / story_dir.name
            dest.mkdir(parents=True, exist_ok=True)
            for src in sorted(p for p in story_dir.rglob('*') if p.is_file()):
                if src.name.lower() in DROP_NAMES or src.name.lower().endswith(DROP_SUFFIXES):
                    try:
                        src.unlink()
                    except OSError:
                        pass
                    continue
                target = dest / src.name
                if target.exists() and target.resolve() != src.resolve():
                    if target.stat().st_size >= src.stat().st_size:
                        src.unlink()
                        continue
                    target.unlink()
                shutil.move(str(src), str(target))
                stats['moved'] += 1
        shutil.rmtree(story_root, ignore_errors=True)
    thumb_root = pkg / 'thumb'
    if thumb_root.is_dir():
        for src in sorted(p for p in thumb_root.rglob('*') if p.is_file()):
            target = pkg / src.name
            if not target.exists():
                shutil.move(str(src), str(target))
                stats['moved'] += 1
        shutil.rmtree(thumb_root, ignore_errors=True)
    for bin_file in list(pkg.rglob('*.bin')):
        try:
            bin_file.unlink()
            stats['bins'] += 1
        except OSError:
            pass
    for story_dir in sorted(p for p in pkg.iterdir() if p.is_dir() and CHARACTER_STORY_RE.match(p.name)):
        available = {f.name for f in story_dir.iterdir() if f.is_file()}
        for jf in list(story_dir.glob('story.json')) + list(story_dir.glob('*.model3.json')):
            if _rewrite_json(jf, available):
                stats['json'] += 1
    for folder in sorted((p for p in pkg.rglob('*') if p.is_dir()), key=lambda p: len(p.parts), reverse=True):
        try:
            if not any(folder.iterdir()):
                folder.rmdir()
                stats['dirs'] += 1
        except OSError:
            pass
    return stats


def main():
    ap = argparse.ArgumentParser(description='把已下载的人物 Bundle 合成为 <人物编号>/ 资源包（立绘 + 剧情 L2D 平铺）')
    ap.add_argument('--manifest', default='')
    ap.add_argument('--raw-dir', default='')
    ap.add_argument('--output-root', default='catalog_asset_library')
    ap.add_argument('--base-url', default='')
    ap.add_argument('--character-id', default='')
    ap.add_argument('--workers', type=int, default=8)
    ap.add_argument('--red-blue-max', type=int, default=25, help='L2D 红色块透明化阈值：B 上限，默认 25（0–40）')
    ap.add_argument('--red-green-max', type=int, default=48, help='L2D 红色块透明化阈值：G 上限，默认 48（0–64）')
    ap.add_argument('--flatten-only', action='store_true', help='只把已转换的资源包压平，不做下载/转换')
    a = ap.parse_args()

    if a.flatten_only:
        root = Path(a.output_root).resolve()
        if not root.is_dir():
            raise SystemExit(f'资源库不存在：{root}')
        for pkg in sorted(p for p in root.iterdir() if p.is_dir() and CHARACTER_ID_RE.match(p.name)):
            stats = flatten_package(pkg)
            print(f'[FLAT] {pkg.name}: moved={stats["moved"]} bin={stats["bins"]} json={stats["json"]} rmdir={stats["dirs"]}', flush=True)
        return 0

    if not a.manifest or not a.raw_dir or not a.base_url:
        raise SystemExit('--manifest / --raw-dir / --base-url 不可为空（或用 --flatten-only 只压平）')

    manifest = Path(a.manifest).resolve()
    raw = Path(a.raw_dir).resolve()
    library_root = Path(a.output_root).resolve()
    if not manifest.is_file():
        raise SystemExit(f'人物提取清单不存在：{manifest}')
    data = json.loads(manifest.read_text(encoding='utf-8-sig'))
    names = data.get('downloaded') or []
    if not names:
        raise SystemExit('人物下载清单中没有已下载的 Bundle，无法进入资源维护器转换流程。')

    forced = str(a.character_id or data.get('character_id') or '').strip()
    groups, skipped = group_bundles(names, raw, forced)
    if not groups:
        raise SystemExit('清单中没有能归属到人物编号的 Bundle；独立人物提取只处理人物资源。')
    library_root.mkdir(parents=True, exist_ok=True)
    print(f'[CHARACTER PLAN] 人物={len(groups)} 跳过={len(skipped)} 输出根={library_root}', flush=True)
    if skipped:
        preview = '、'.join(skipped[:5])
        print(f'[CHARACTER SKIP] {len(skipped)} 个 Bundle 无唯一人物编号，不进入人物包：{preview}{" …" if len(skipped) > 5 else ""}', flush=True)

    failures = 0
    for cid in sorted(groups):
        rc = convert_character(cid, groups[cid], raw=raw, library_root=library_root, base_url=a.base_url,
                               workers=a.workers, blue_max=a.red_blue_max, green_max=a.red_green_max)
        if rc != 0:
            failures += 1
            print(f'[CHARACTER FAILED] {cid} 返回 {rc}', flush=True)
    print(f'[CHARACTER DONE] 成功={len(groups) - failures} 失败={failures}', flush=True)
    return 0 if failures == 0 else 1


if __name__ == '__main__':
    raise SystemExit(main())
