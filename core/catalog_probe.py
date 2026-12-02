# -*- coding: utf-8 -*-
"""按版本范围探测 Catalog 地址（多段 + 多线程）。

游戏每次更新只是把 ``/aas/<版本号>/aa/catalog_1.bin`` 里的数字往上加，路径模板本身不变。
版本号是**稀疏**的（实测 14774 / 14794 / 14834 存在，14790 / 14793 / 14800 不存在），
所以既不能跳号猜、也不能「命中第一个就停」——真正要的是**范围内最大的那个**。

这里的做法：把 [起始, 结束] 切成若干段，每段一个线程池并发探测，
范围内**每一个版本号都会被请求到**，最后取命中里最大的版本号。
单请求 0.2~0.3s，几乎全是 RTT，因此并发是唯一有效的加速手段。

用法（命令行）::

    python catalog_probe.py --start 14794 --end 14894
    python catalog_probe.py --start 14794 --end 14994 --segments 4 --per-segment 4
"""
from __future__ import annotations

import argparse
import re
import sys
import threading
import time
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable

import net_fetch

HOST = 'https://api.abyss-prod-r18.dotabyss.dmmgames.com'
PATH_TEMPLATE = '/resources/webgl/r18/aas/{version}/aa/catalog_1.bin'

RANGE_BYTES = 64
MIN_BYTES = 1_000_000

# 范围与并发默认值
DEFAULT_SPAN = 100          # 默认往后探 100 个版本号
DEFAULT_SEGMENTS = 3        # 分成几段并行
DEFAULT_PER_SEGMENT = 4     # 每段内并发
MAX_SEGMENTS = 8
MAX_PER_SEGMENT = 8
DEFAULT_TIME_BUDGET = 120.0

# 连续这么多次网络异常（不是 403）就认为通道有问题，该段停止
MAX_CONSECUTIVE_ERRORS = 3


@dataclass
class ProbeResult:
    found: bool = False
    version: str = ''
    url: str = ''
    size: int = 0
    probed: int = 0
    total: int = 0
    last_version: str = ''
    reason: str = ''
    cancelled: bool = False
    hits: list = field(default_factory=list)   # [(version, size)]，版本号降序

    @property
    def hit_versions(self) -> list:
        return [v for v, _s in self.hits]


def catalog_url(version: str | int) -> str:
    return HOST + PATH_TEMPLATE.format(version=int(version))


def parse_total(headers) -> int:
    """从 Content-Range / Content-Length 里取对象总大小。"""
    content_range = ''
    content_length = ''
    try:
        for key, value in (headers or {}).items():
            low = str(key).lower()
            if low == 'content-range':
                content_range = str(value)
            elif low == 'content-length':
                content_length = str(value)
    except Exception:
        pass
    match = re.search(r'/(\d+)\s*$', content_range)
    if match:
        return int(match.group(1))
    if content_length.isdigit():
        return int(content_length)
    return 0


def probe_version(version: str | int, timeout: int = 25, pinned: bool = True) -> tuple[str, int]:
    """探测单个版本号。

    返回 ``('hit', 总字节数)`` / ``('miss', 状态码)`` / ``('error', 状态码)``。
    CDN 对「不存在的对象」和「被拦的请求」都回 403，所以 403 一律当 miss 处理。

    ``pinned=False`` 时才允许在 TLS 指纹被拒后换下一个指纹（会多花请求），
    只用在学习可用指纹的那一次。
    """
    url = catalog_url(version)
    headers = {
        'Accept': '*/*',
        'Accept-Encoding': 'identity',
        'Range': f'bytes=0-{RANGE_BYTES - 1}',
    }
    try:
        resp = net_fetch.open_stream(url, headers=headers, timeout=timeout,
                                     pinned_profile=pinned)
    except urllib.error.HTTPError as exc:
        if exc.code in (403, 404):
            return 'miss', exc.code
        return 'error', exc.code
    except Exception:
        return 'error', 0
    try:
        status = int(resp.status_code or 0)
        size = parse_total(getattr(resp, 'headers', None))
        try:
            next(iter(resp.iter_content(RANGE_BYTES)), b'')
        except Exception:
            pass
        if status in (200, 206) and size >= MIN_BYTES:
            return 'hit', size
        if status in (403, 404):
            return 'miss', status
        return 'error', status
    finally:
        try:
            resp.close()
        except Exception:
            pass


def _split_range(lo: int, hi: int, segments: int) -> list[tuple[int, int]]:
    """把 [lo, hi] 切成 segments 个尽量等长的连续区间。"""
    segments = max(1, min(MAX_SEGMENTS, int(segments)))
    count = hi - lo + 1
    if count <= 0:
        return []
    segments = min(segments, count)
    base, extra = divmod(count, segments)
    out = []
    cursor = lo
    for i in range(segments):
        size = base + (1 if i < extra else 0)
        if size <= 0:
            continue
        out.append((cursor, cursor + size - 1))
        cursor += size
    return out


def scan_range(start_version: str | int,
               end_version: str | int | None = None,
               span: int = DEFAULT_SPAN,
               segments: int = DEFAULT_SEGMENTS,
               per_segment: int = DEFAULT_PER_SEGMENT,
               time_budget: float = DEFAULT_TIME_BUDGET,
               on_step: Callable[[str, str, int, int], None] | None = None,
               should_stop: Callable[[], bool] | None = None) -> ProbeResult:
    """探测 [start, end] 内每一个版本号，返回命中里最大的那个。

    范围包含两端。``end`` 省略时取 ``start + span``。
    每一段内部用线程池并发，段与段之间也并行——总并发 = segments × per_segment。
    ``on_step(version, kind, done, total)`` 用于刷进度，kind 是 hit / miss / error。
    """
    lo = int(str(start_version).strip())
    hi = int(str(end_version).strip()) if end_version not in (None, '') else lo + int(span)
    if hi < lo:
        lo, hi = hi, lo
    total = hi - lo + 1

    result = ProbeResult(last_version=str(lo), total=total)
    started = time.time()
    per_segment = max(1, min(MAX_PER_SEGMENT, int(per_segment)))
    chunks = _split_range(lo, hi, segments)
    if not chunks:
        result.reason = '范围为空'
        return result

    lock = threading.Lock()
    stop_flag = threading.Event()
    done = 0

    def finished(version: str, kind: str, value) -> None:
        nonlocal done
        with lock:
            done += 1
            result.probed = done
            if int(version) > int(result.last_version):
                result.last_version = str(version)
            if kind == 'hit':
                result.hits.append((str(version), int(value)))
            local_done = done
        if on_step is not None:
            try:
                on_step(str(version), kind, local_done, total)
            except Exception:
                pass

    def run_segment(seg_lo: int, seg_hi: int) -> None:
        errors = 0
        with ThreadPoolExecutor(max_workers=per_segment) as pool:
            futures = []
            for version in range(seg_lo, seg_hi + 1):
                if stop_flag.is_set():
                    break
                if should_stop is not None and should_stop():
                    stop_flag.set()
                    break
                if time.time() - started > time_budget:
                    stop_flag.set()
                    break
                futures.append((version, pool.submit(probe_version, str(version))))
            for version, future in futures:
                # 取消要在「已经提交、正在等待」这一层也生效，
                # 否则请求一发完就再也停不下来了。
                if stop_flag.is_set():
                    future.cancel()
                    continue
                if should_stop is not None and should_stop():
                    stop_flag.set()
                    future.cancel()
                    continue
                if time.time() - started > time_budget:
                    stop_flag.set()
                    future.cancel()
                    continue
                try:
                    kind, value = future.result()
                except Exception:
                    kind, value = 'error', 0
                finished(str(version), kind, value)
                if kind == 'error':
                    errors += 1
                    if errors >= MAX_CONSECUTIVE_ERRORS:
                        stop_flag.set()
                        break
                else:
                    errors = 0

    outer = ThreadPoolExecutor(max_workers=len(chunks))
    try:
        for seg_lo, seg_hi in chunks:
            outer.submit(run_segment, seg_lo, seg_hi)
        outer.shutdown(wait=True)
    finally:
        try:
            outer.shutdown(wait=False)
        except Exception:
            pass

    result.cancelled = stop_flag.is_set() and result.probed < total
    if result.hits:
        result.hits.sort(key=lambda item: int(item[0]), reverse=True)
        best_version, best_size = result.hits[0]
        result.found = True
        result.version = best_version
        result.size = best_size
        result.url = catalog_url(best_version)
        if len(result.hits) == 1:
            result.reason = f'命中版本 {best_version}'
        else:
            result.reason = f'命中 {len(result.hits)} 个版本，最新为 {best_version}'
        return result

    if result.cancelled:
        head = '已取消' if (should_stop is not None and should_stop()) else '已中止'
        result.reason = f'{head}：{lo}–{hi} 内没有可用版本（已探测 {result.probed}/{total}）'
    else:
        result.reason = f'{lo}–{hi} 共 {total} 个版本号都没有命中'
    return result


def scan(start_version: str | int, **kwargs) -> ProbeResult:
    """兼容旧接口：``scan(start)`` 等价于往后探 ``DEFAULT_SPAN`` 个版本号。"""
    return scan_range(start_version, **kwargs)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description='按版本范围探测 Catalog 地址（多段多线程）')
    ap.add_argument('--start', required=True, help='起始版本号，例如当前使用的 14794')
    ap.add_argument('--end', default=None, help='结束版本号；省略则 start + span')
    ap.add_argument('--span', type=int, default=DEFAULT_SPAN, help=f'结束版本省略时的跨度（默认 {DEFAULT_SPAN}）')
    ap.add_argument('--segments', type=int, default=DEFAULT_SEGMENTS, help=f'并发段数（1–{MAX_SEGMENTS}）')
    ap.add_argument('--per-segment', type=int, default=DEFAULT_PER_SEGMENT, help='每段内并发数')
    ap.add_argument('--time-budget', type=float, default=DEFAULT_TIME_BUDGET, help='整体时间预算（秒）')
    ap.add_argument('--quiet', action='store_true', help='只打印命中结果')
    args = ap.parse_args(argv)

    def on_step(version: str, kind: str, done: int, total: int) -> None:
        if args.quiet:
            return
        mark = {'hit': '命中', 'miss': '无', 'error': '异常'}[kind]
        print(f'[PROBE] {done}/{total} 版本 {version} -> {mark}', flush=True)

    t0 = time.time()
    result = scan_range(args.start, args.end, span=args.span, segments=args.segments,
                        per_segment=args.per_segment, time_budget=args.time_budget,
                        on_step=on_step)
    elapsed = time.time() - t0
    if result.found:
        for version, size in result.hits:
            print(f'[PROBE] 命中 {version}（{size:,} 字节）{catalog_url(version)}', flush=True)
        print(f'[PROBE] 最新可用版本 {result.version}，探测 {result.probed}/{result.total} 个，'
              f'耗时 {elapsed:.2f}s', flush=True)
        return 0
    print(f'[PROBE] 未找到：{result.reason}（耗时 {elapsed:.2f}s）', flush=True)
    return 1


if __name__ == '__main__':
    sys.exit(main())
