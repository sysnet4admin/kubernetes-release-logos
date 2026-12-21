#!/usr/bin/env python3
"""Regenerate thumbnails, SVG view pages and the README gallery from logos.tsv.

Usage:  python3 scripts/gen_gallery.py [--width 400] [--cols 3]

logos.tsv is the source of truth: one row per release, newest first is not
required (this script sorts by version descending). Thumbnails are written to
thumbs/vX.YY.png and are only rebuilt when missing or older than the source.

Requires: Pillow, plus rsvg-convert (librsvg) to turn SVG sources into PNG.
"""
import argparse
import collections
import csv
import html
import pathlib
import shutil
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
TSV = ROOT / "logos.tsv"
README = ROOT / "README.md"
THUMBS = ROOT / "thumbs"
VIEWS = ROOT / "view"
START, END = "<!-- gallery:start -->", "<!-- gallery:end -->"


def load_rows():
    with TSV.open() as f:
        rows = list(csv.DictReader(f, delimiter="\t"))
    for r in rows:
        r["file"] = r["file"].strip()
        r["codename"] = r["codename"].strip()
        r["treatment"] = (r.get("treatment") or "").strip()
        r["keyline"] = None
        r["keyline_sharp"] = False
        t = r["treatment"]
        if t.startswith("keyline"):
            if t.split(":")[0] == "keyline-sharp":
                r["keyline_sharp"] = True
            elif t.split(":")[0] != "keyline":
                sys.exit(f"{r['version']}: unknown treatment {t!r} (expected empty, "
                         f"'reviewed', 'keyline[:<fraction>]' or "
                         f"'keyline-sharp[:<fraction>]')")
            # `keyline` uses the default width, `keyline:0.015` overrides it.
            # Spiky silhouettes need a thinner band: at the default 0.04 the
            # notches between v1.15's fur points fill in and the wolf goes round.
            _, _, arg = t.partition(":")
            if arg:
                try:
                    r["keyline"] = float(arg)
                except ValueError:
                    sys.exit(f"{r['version']}: keyline width {arg!r} is not a number")
                if not 0 < r["keyline"] < 0.5:
                    sys.exit(f"{r['version']}: keyline width {arg} is out of range "
                             f"(expected a fraction between 0 and 0.5)")
            r["treatment"] = "keyline"
        elif t not in ("", "reviewed"):
            sys.exit(f"{r['version']}: unknown treatment {t!r} (expected empty, "
                     f"'reviewed', 'keyline[:<fraction>]' or "
                     f"'keyline-sharp[:<fraction>]')")
        src = ROOT / r["file"]
        if not src.exists():
            sys.exit(f"missing image: {r['file']} (referenced by {r['version']})")
    def key(r):
        major, minor = r["version"].lstrip("v").split(".")
        return (int(major), int(minor))
    return sorted(rows, key=key, reverse=True)


def _strip_flat_background(im, tol: int = 26, light: int = 150,
                           min_removed: float = 0.15) -> bool:
    """Lift an image off the flat white it was flattened onto upstream, in place.

    A few release logos are baked onto opaque white, which reads as a bright box
    on GitHub's dark theme. The background is found by flooding inward from the
    border through *light* pixels only, so the artwork's own outline stops it and
    white inside the drawing is never reached.

    This must run at full resolution. Downscaling first thins dark outlines and
    lightens them by averaging, which opens a one-pixel leak: on the 400px
    version of v1.31 the flood slipped through the dog's outline and ate the
    white chest fur and part of the sailor hat.

    Pixels in the background region are un-matted rather than cleared: treating
    each as artwork composited over white, `a = 1 - min(r,g,b)/255` recovers the
    coverage and the colour is un-premultiplied. Downscaling afterwards then
    anti-aliases the cut edge for free.

    Returns False, changing nothing, when the border is not white (v1.14 and
    v1.20 sit on dark navy that is part of the illustration), when the artwork
    fills the frame (v1.11 is a pencil sketch whose paper is the drawing), or
    when the flood barely moves.
    """
    w, h = im.size
    px = im.load()
    edge = ([(x, 0) for x in range(w)] + [(x, h - 1) for x in range(w)]
            + [(0, y) for y in range(h)] + [(w - 1, y) for y in range(h)])
    white_edge = [xy for xy in edge if px[xy][3] >= 250 and min(px[xy][:3]) >= 255 - tol]
    if not any(px[xy][3] >= 250 for xy in edge):
        return False
    if len(white_edge) < len(edge) * 0.6:
        return False

    seen = bytearray(w * h)
    dq = collections.deque(white_edge)
    region = []
    while dq:
        x, y = dq.popleft()
        i = y * w + x
        if seen[i]:
            continue
        r, g, b, a = px[x, y]
        if a < 250 or min(r, g, b) < light:
            continue
        seen[i] = 1
        region.append((x, y))
        if x > 0: dq.append((x - 1, y))
        if x < w - 1: dq.append((x + 1, y))
        if y > 0: dq.append((x, y - 1))
        if y < h - 1: dq.append((x, y + 1))

    if len(region) < w * h * min_removed:
        return False

    for x, y in region:
        r, g, b, _ = px[x, y]
        a = 1.0 - min(r, g, b) / 255.0
        if a <= 0.02:
            px[x, y] = (r, g, b, 0)
        else:
            inv = (1.0 - a) * 255.0
            px[x, y] = (min(255, max(0, round((r - inv) / a))),
                        min(255, max(0, round((g - inv) / a))),
                        min(255, max(0, round((b - inv) / a))),
                        round(a * 255))
    return True


def _add_keyline(im, band: int, sharp: bool = False):
    """Lay a white band under the artwork, the way a die-cut sticker keeps one.

Two offset shapes, because the right one depends on the silhouette:

    - round (default): blur the alpha and threshold it. The blur is isotropic, so
      the band follows the shape evenly and every corner comes out curved. Right
      for organic outlines like v1.31's dog.
    - sharp: dilate with `ImageFilter.MaxFilter`, a square window, which keeps
      corners angular. Right when the angles *are* the artwork: a round offset
      blunts v1.15's fur spikes and fills the V notches between them with arcs,
      which is exactly the character that logo is made of.

    The round threshold is soft rather than binary, leaving the band's own edge
    anti-aliased. The sharp one is binary and relies on the downscale for that.

    Like the background strip, this runs before the downscale. Done on the 400px
    thumbnail the band is a handful of hard-edged pixels and reads as jagged.

    The canvas is padded first so the band is not clipped where the artwork
    reaches the edge, as v1.13's wingtips do.
    """
    from PIL import Image, ImageFilter

    pad = band + 2
    w, h = im.size
    padded = Image.new("RGBA", (w + pad * 2, h + pad * 2), (255, 255, 255, 0))
    padded.paste(im, (pad, pad))

    alpha = padded.getchannel("A")
    if sharp:
        halo = alpha.filter(ImageFilter.MaxFilter(band * 2 + 1))
    else:
        # A step edge blurred by sigma sits at ~17/255 about 1.5*sigma outside
        # the original boundary, so sigma = band/1.5 grows it by roughly `band`.
        sigma = max(1.0, band / 1.5)
        blurred = alpha.filter(ImageFilter.GaussianBlur(sigma))
        lo, hi = 11, 23
        halo = blurred.point(
            lambda v: 0 if v <= lo else 255 if v >= hi else round((v - lo) * 255 / (hi - lo))
        )

    out = Image.new("RGBA", padded.size, (255, 255, 255, 0))
    out.paste(Image.new("RGBA", padded.size, (255, 255, 255, 255)), (0, 0), halo)
    out.alpha_composite(padded)
    return out


def make_thumb(src: pathlib.Path, dst: pathlib.Path, width: int,
               strip: bool = True, keyline: float = 0.0,
               keyline_sharp: bool = False) -> tuple:
    """Build one thumbnail. Returns (rebuilt, background_stripped).

    Everything happens at the source's own resolution and the downscale comes
    last, so the resize anti-aliases both the background cut and the keyline.
    SVG sources are rendered large first when a keyline is wanted, for the same
    reason.
    """
    if dst.exists() and dst.stat().st_mtime >= src.stat().st_mtime:
        return False, False
    dst.parent.mkdir(exist_ok=True)

    try:
        from PIL import Image
    except ImportError:
        sys.exit("Pillow is required (pip install pillow)")

    if src.suffix.lower() == ".svg":
        if not shutil.which("rsvg-convert"):
            sys.exit("rsvg-convert not found (brew install librsvg)")
        render_at = width * 4 if keyline else width
        subprocess.run(["rsvg-convert", "-w", str(render_at), str(src), "-o", str(dst)],
                       check=True)
        if not keyline:
            return True, False
        im = Image.open(dst).convert("RGBA")
        stripped = False
    else:
        im = Image.open(src).convert("RGBA")
        stripped = _strip_flat_background(im) if strip else False

    if keyline:
        im = _add_keyline(im, max(2, round(keyline * max(im.size))), keyline_sharp)

    im.thumbnail((width, width), Image.LANCZOS)
    im.save(dst)
    return True, stripped


def warn_if_unreadable(path: pathlib.Path, version: str, max_dark: float = 0.60) -> None:
    """Point out artwork that may disappear on GitHub's dark theme."""
    try:
        from PIL import Image
    except ImportError:
        return
    im = Image.open(path).convert("RGBA")
    # Pillow 12.1 renamed getdata() to get_flattened_data()
    pixels = im.get_flattened_data() if hasattr(im, "get_flattened_data") else im.getdata()
    px = [p for p in pixels if p[3] >= 200]
    if not px:
        return
    dark = sum(1 for p in px if 0.299 * p[0] + 0.587 * p[1] + 0.114 * p[2] < 70)
    if dark / len(px) > max_dark:
        print(f"  note: {version} is {dark / len(px):.0%} near-black; check it on a "
              f"dark background, and consider treatment=keyline in logos.tsv")


def link(r) -> str:
    """What a gallery link opens, always inside GitHub.

    PNG and JPEG go to the file, which GitHub shows at full width. An SVG goes to
    its view page, because GitHub shows the file itself at whatever size it
    declares: about 150px for v1.36 and v1.37, which declare none.
    """
    return f"view/{r['version']}.md" if r["file"].endswith(".svg") else r["file"]


def still_png(r):
    """The still PNG committed beside an animated SVG, or None."""
    png = pathlib.PurePosixPath(r["file"]).with_suffix(".png").as_posix()
    return png if r["file"].endswith(".svg") and (ROOT / png).exists() else None


def write_views(rows) -> int:
    """Write view/vX.YY.md for every SVG and drop pages that no longer apply."""
    pages = {}
    for r in rows:
        if not r["file"].endswith(".svg"):
            continue
        alt = html.escape(r["codename"], quote=True)
        files = f"[svg](../{r['file']})"
        if still_png(r):
            files += f" | [png](../{still_png(r)})"
        pages[f"{r['version']}.md"] = (
            "<!-- Generated by scripts/gen_gallery.py. Do not edit. -->\n"
            f"# {r['version']}: {r['codename']}\n\n"
            f"Original file: {files}\n\n"
            f'<a href="../{r["file"]}"><img src="../{r["file"]}" width="100%" alt="{alt}"></a>\n'
        )
    VIEWS.mkdir(exist_ok=True)
    for old in VIEWS.glob("v*.md"):
        if old.name not in pages:
            old.unlink()
    for name, text in pages.items():
        (VIEWS / name).write_text(text)
    return len(pages)


def render(rows, cols, display_width):
    out = ["<table>"]
    for i in range(0, len(rows), cols):
        out.append("  <tr>")
        chunk = rows[i:i + cols]
        for r in chunk:
            name = html.escape(r["codename"], quote=False)
            alt = html.escape(r["codename"], quote=True)
            ver = html.escape(r["version"], quote=False)
            still = still_png(r)
            both = f'<br><a href="{link(r)}">svg</a> | <a href="{still}">png</a>' if still else ""
            out.append(
                f'    <td align="center" width="{100 // cols}%">'
                f'<a href="{link(r)}">'
                f'<img src="thumbs/{ver}.png" width="{display_width}" alt="{alt}">'
                f"</a><br><b>{ver}</b><br>{name}{both}</td>"
            )
        for _ in range(cols - len(chunk)):
            out.append(f'    <td align="center" width="{100 // cols}%"></td>')
        out.append("  </tr>")
    out.append("</table>")
    return "\n".join(out)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--width", type=int, default=400, help="thumbnail pixel width")
    ap.add_argument("--cols", type=int, default=3, help="gallery columns")
    ap.add_argument("--display-width", type=int, default=240, help="<img width> in README")
    ap.add_argument("--keep-background", action="store_true",
                    help="do not touch thumbnail backgrounds at all")
    ap.add_argument("--keyline", type=float, default=0.04,
                    help="default die-cut band width, as a fraction of the logo's "
                         "longest side; logos.tsv can override it per release")
    args = ap.parse_args()

    rows = load_rows()
    built = stripped = keylined = 0
    for r in rows:
        dst = THUMBS / f"{r['version']}.png"
        treatment = r["treatment"]
        want_keyline = treatment == "keyline" and not args.keep_background
        rebuilt, was_stripped = make_thumb(
            ROOT / r["file"], dst, args.width,
            strip=not args.keep_background,
            keyline=(r["keyline"] or args.keyline) if want_keyline else 0.0,
            keyline_sharp=r["keyline_sharp"])
        if not rebuilt:
            continue
        built += 1
        if was_stripped:
            stripped += 1
        if want_keyline:
            keylined += 1
        elif not treatment and not args.keep_background:
            warn_if_unreadable(dst, r["version"])

    views = write_views(rows)

    text = README.read_text()
    if START not in text or END not in text:
        sys.exit(f"README.md is missing the {START} / {END} markers")
    head, rest = text.split(START, 1)
    _, tail = rest.split(END, 1)
    README.write_text(f"{head}{START}\n{render(rows, args.cols, args.display_width)}\n{END}{tail}")

    print(f"{len(rows)} releases, {built} thumbnail(s) rebuilt, "
          f"{stripped} background(s) removed, {keylined} keylined, {views} SVG page(s)")


if __name__ == "__main__":
    main()
