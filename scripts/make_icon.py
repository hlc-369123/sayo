#!/usr/bin/env python3
"""把品牌图标源图转换为 app 所需格式（PNG / ICO / ICNS）。

平台差异（必须区分，否则 Windows 图标会变回难看的直角黑方块）：

  · macOS：图标做成「圆角 + 四周透明留白」（make_macos_icon，图形约 74% 居中）。
    早期版本用「满幅方角化 + 赌系统裁圆角」，但 macOS 27 不再对铺满图标自动
    套 squircle 蒙版，导致 Launchpad/桌面显示成方角黑块（客户实测）。故改为把
    圆角和留白直接画进图标本身，任何系统都显示圆角。

  · Windows 不做方角化也不裁圆角：桌面/任务栏快捷方式直接显示 ICO 自身的 alpha，
    必须保留源图的透明圆角。若做满幅方角，桌面图标就显示成直角黑方块（历史 bug）。
    无 Pillow 环境时用仓库里的 .workbuddy/build_icons.py（标准库实现）兜底。

  · Linux：保留源图透明圆角。
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "assets"
# 优先用当前黑底成品图；其次退回 icon-source.png
SOURCE = ASSETS / "icon-app-1024.png"
if not SOURCE.exists():
    SOURCE = ASSETS / "icon-source.png"
if not SOURCE.exists():
    SOURCE = ASSETS / "icon.png"

SIZE = 1024


def make_full_bleed(img) -> "Image.Image":
    """把任意源图变成满幅方角不透明方形（macOS 26+ 免「监狱」的必要条件）。"""
    from PIL import Image

    img = img.convert("RGBA")
    if img.size != (SIZE, SIZE):
        img = img.resize((SIZE, SIZE), Image.LANCZOS)
    # 取画布四边中点像素的平均色作为背景延伸色（图形自身的背景色）
    w, h = img.size
    samples = [img.getpixel((w // 2, 2)), img.getpixel((w // 2, h - 3)),
               img.getpixel((2, h // 2)), img.getpixel((w - 3, h // 2))]
    opaque = [p for p in samples if p[3] > 200] or [(10, 10, 12, 255)]
    bg = tuple(sum(p[i] for p in opaque) // len(opaque) for i in range(3))

    base = Image.new("RGBA", (SIZE, SIZE), bg + (255,))
    base.alpha_composite(img)
    # 强制所有像素 alpha=255（边缘任何 ≤252 的半透明都会触发系统底板）
    px = base.load()
    for y in range(SIZE):
        for x in range(SIZE):
            r, g, b, _ = px[x, y]
            if _ != 255:
                px[x, y] = (r, g, b, 255)
    return base



def make_macos_icon(img) -> "Image.Image":
    """macOS 图标：圆角 + 四周透明留白，任何系统都显示圆角（不依赖系统裁切）。

    旧实现用 make_full_bleed 把图标做成「满幅方角铺满 1024」，赌 macOS 对铺满
    图标自动套 squircle 圆角蒙版——但 macOS 27（客户实测）不再裁，方角黑底直接
    露出（Launchpad 显示成方块）。现改为把圆角+留白直接画进图标本身：
    黑底图形缩到约 74% 居中、四周透明、四角按 squircle 比例圆角。
    背景保持不透明黑（图形本体），只是四周留白为透明。
    """
    from PIL import Image, ImageDraw, ImageFilter

    img = img.convert("RGBA")
    w, h = img.size
    # 图形占比：macOS 图标惯例 ~74%，四周留白
    scale = 0.74
    inner = int(round(w * scale))
    small = img.resize((inner, inner), Image.LANCZOS)
    # 画布
    canvas = Image.new("RGBA", (w, h), (0, 0, 0, 0))
    off = (w - inner) // 2
    canvas.alpha_composite(small, (off, off))
    # 圆角蒙版（squircle 比例 ~22.4% of 内框），4× 超采样平滑
    ss = 4
    radius = int(round(inner * 0.2237))
    mask = Image.new("L", (w * ss, h * ss), 0)
    # 只对「图形所在的内框区域」裁圆角（四周留白已是透明，不影响）
    d = ImageDraw.Draw(mask)
    d.rounded_rectangle(
        (off * ss, off * ss, (off + inner) * ss - 1, (off + inner) * ss - 1),
        radius=radius * ss, fill=255)
    mask = mask.resize((w, h), Image.LANCZOS)
    canvas.putalpha(mask)
    return canvas


def make_rounded(out_img) -> Path:
    """生成 README 用的圆角透明图标：与桌面图标同源（已含圆角+留白），直接输出。

    out_img 在 macOS 上已是 make_macos_icon 产出的「圆角+四周透明留白」图，
    直接保存即可；不再二次裁角（避免把留白也裁掉）。"""
    from PIL import Image

    rounded = out_img.convert("RGBA")
    out = ASSETS / "icon-rounded.png"
    rounded.save(str(out))
    return out


def make_png_ico() -> Path:
    """按平台生成各自专属的图标文件，两边互不覆盖。

    macOS  → assets/icon.png   （满幅方角化，供 iconutil 生成 icon.icns）
    Windows→ assets/icon-windows.ico（保留源图透明圆角，绝不铺满方角）
    Linux  → assets/icon.png   （保留透明圆角）

    关键点：Windows 构建不写 icon.png、macOS 构建不写 icon-windows.ico。
    这样仓库里两套图标永远各归各的，不会出现「Windows 构建把 Mac 图标改掉」
    或「Mac 构建把 Windows 桌面图标改成直角方块」。
    """
    from PIL import Image

    img = Image.open(SOURCE)
    if img.format is None:
        raise SystemExit(f"图标源图无效：{SOURCE}")

    if sys.platform == "win32":
        out = ASSETS / "icon-windows.ico"
        img.convert("RGBA").save(
            str(out),
            sizes=[(16, 16), (24, 24), (32, 32), (48, 48),
                   (64, 64), (128, 128), (256, 256)])
        return out

    if sys.platform == "darwin":
        # macOS：圆角 + 四周透明留白，任何系统都显示圆角（不赌系统裁切）
        out_img = make_macos_icon(img)
    else:
        # Linux 桌面图标：保留源图透明圆角，绝不铺满方角
        out_img = img.convert("RGBA")
        if out_img.size != (SIZE, SIZE):
            out_img = out_img.resize((SIZE, SIZE), Image.LANCZOS)
    out = ASSETS / "icon.png"
    out_img.save(str(out))
    make_rounded(out_img)          # README 用：与桌面同源的圆角透明图标
    return out


def make_icns(png: Path) -> Path | None:
    if sys.platform != "darwin" or not shutil.which("iconutil"):
        return None
    iconset = ASSETS / "icon.iconset"
    if iconset.exists():
        shutil.rmtree(iconset)
    iconset.mkdir(parents=True)
    for s in (16, 32, 64, 128, 256, 512, 1024):
        subprocess.run(["sips", "-z", str(s), str(s), str(png),
                        "--out", str(iconset / f"icon_{s}x{s}.png")],
                       check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        if s <= 512:
            subprocess.run(["sips", "-z", str(s * 2), str(s * 2), str(png),
                            "--out", str(iconset / f"icon_{s}x{s}@2x.png")],
                           check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    out = ASSETS / "icon.icns"
    subprocess.run(["iconutil", "-c", "icns", str(iconset), "-o", str(out)], check=True)
    shutil.rmtree(iconset, ignore_errors=True)
    return out


if __name__ == "__main__":
    out = make_png_ico()
    if out.suffix == ".ico":
        print("ICO(Windows):", out)
    else:
        print("PNG/ICO:", out)
        icns = make_icns(out)
        print("ICNS:", icns or "非 macOS，跳过")
