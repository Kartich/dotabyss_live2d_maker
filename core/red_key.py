# -*- coding: utf-8 -*-
"""红色块（chroma key）判定。

旧资源和大部分贴图用的是纯红 ff0005 / ff0000（G=0，B<=5）。
13254 之后的新资源把关键色抬到了 ff2d00 这一档（G 到 0x2d=45），
所以判定从「G 必须为 0」放宽成「G 不超过容差、B 不超过 25、R 拉满」。

放宽是有边界的：R>=250、B<=25、G<=48 这个窄楔形只覆盖
ff0000 / ff0005 / ff0018 / ff1100 / ff2d00 这一类关键色。
插画里正常的红橙（例如 255,86,41 / 255,52,24）G 或 B 会超出，
不会被误吞——这是「别把正常贴图颜色破坏掉」的硬约束。
"""
from __future__ import annotations

R_MIN = 250
G_MAX = 48
B_MAX = 25


def is_key_red(r: int, g: int, b: int, g_max: int = G_MAX, b_max: int = B_MAX) -> bool:
    return r >= R_MIN and g <= g_max and b <= b_max


def key_mask(img, g_max: int = G_MAX, b_max: int = B_MAX):
    """返回 (mask, changed) —— mask 为 L 模式，255 表示该像素是关键色。"""
    from PIL import Image
    rgba = img.convert('RGBA')
    r, g, b, a = rgba.split()
    from PIL import ImageChops
    r_ok = r.point(lambda v: 255 if v >= R_MIN else 0)
    g_ok = g.point(lambda v: 255 if v <= g_max else 0)
    b_ok = b.point(lambda v: 255 if v <= b_max else 0)
    a_ok = a.point(lambda v: 255 if v > 0 else 0)
    mask = ImageChops.multiply(ImageChops.multiply(r_ok, g_ok), ImageChops.multiply(b_ok, a_ok))
    return mask, mask.getbbox() is not None


def strip_red_block(img, g_max: int = G_MAX, b_max: int = B_MAX):
    """把关键色像素置为全透明，返回 (新图层, 影响像素数)。"""
    from PIL import Image
    rgba = img.convert('RGBA')
    mask, _ = key_mask(rgba, g_max=g_max, b_max=b_max)
    count = sum(mask.histogram()[255:])
    if not count:
        return rgba, 0
    transparent = Image.new('RGBA', rgba.size, (0, 0, 0, 0))
    return Image.composite(transparent, rgba, mask), count


def describe(g_max: int = G_MAX, b_max: int = B_MAX) -> str:
    return f'R>={R_MIN}、G<={g_max}、B<={b_max}'
