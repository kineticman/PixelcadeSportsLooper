#!/usr/bin/env python3
"""Build pixelweb-style ticker logos from ESPN's public team logos.

pixelweb looks for ticker logos at <runtime>/sports/<league>/<abbr>.png, using the
lowercased ESPN team abbreviation. It bundles logos for the pro leagues only, so
college teams (and newer franchises) log "Could not locate sports logo" and get no
art. This script fills those gaps with logos styled like the bundled ones:
32px tall, tightly cropped, hard (binary) alpha edges, and a small flat palette.

Usage:
    python3 tools/fetch_ticker_logos.py mens-college-basketball
    python3 tools/fetch_ticker_logos.py college-football --out pixelcade-runtime/sports
    python3 tools/fetch_ticker_logos.py nhl --only uta --preview /tmp/preview.png

Existing files are skipped unless --force is given. Requires Pillow and requests.
"""
import argparse
import io
import os
import sys

import requests
from PIL import Image, ImageEnhance

ESPN_SPORTS = {
    'mens-college-basketball': 'basketball/mens-college-basketball',
    'womens-college-basketball': 'basketball/womens-college-basketball',
    'college-football': 'football/college-football',
    'college-baseball': 'baseball/college-baseball',
    'nhl': 'hockey/nhl',
    'nba': 'basketball/nba',
    'nfl': 'football/nfl',
    'mlb': 'baseball/mlb',
    'wnba': 'basketball/wnba',
    'usa.1': 'soccer/usa.1',
}

HEIGHT = 32
MAX_WIDTH = 32          # bundled logos: median 32px wide (range 23-42)
PALETTE_COLORS = 4      # bundled logos have a median of 4 colors
SATURATION = 1.25       # LED panels wash out pastel colors
ALPHA_CUTOFF = 128
BG_CLOSE_DISTANCE = 90     # RGB distance under which a logo pixel blends into the team's background
BG_CLOSE_SHARE = 0.20      # outline the logo when this share of its pixels blends in
MIN_BRIGHTNESS = 45     # all-black logos (e.g. Wake Forest) vanish on the panel
# Default art that passes the brightness check but still loses a dark fill on a black
# panel (Ohio State's block O): always use ESPN's dark-background variant for these.
DARK_VARIANT_TEAMS = {'college-football': {'osu'}, 'mens-college-basketball': {'osu'},
                      'womens-college-basketball': {'osu'}}


def fetch_teams(league):
    url = f'https://site.api.espn.com/apis/site/v2/sports/{ESPN_SPORTS[league]}/teams'
    resp = requests.get(url, params={'limit': 1000}, timeout=15)
    resp.raise_for_status()
    teams = resp.json()['sports'][0]['leagues'][0]['teams']
    return [entry['team'] for entry in teams]


def pixelate(png_bytes, margin=0):
    """Return a 32px-tall RGBA image in the bundled-logo style.

    margin reserves that many transparent pixels on every side (for an outline).
    """
    src = Image.open(io.BytesIO(png_bytes)).convert('RGBA')
    bbox = src.getchannel('A').point(lambda a: 255 if a > ALPHA_CUTOFF else 0).getbbox()
    if bbox is None:
        raise ValueError('logo is fully transparent')
    src = src.crop(bbox)

    scale = min((HEIGHT - 2 * margin) / src.height, (MAX_WIDTH - 2 * margin) / src.width)
    size = (max(1, round(src.width * scale)), max(1, round(src.height * scale)))
    # Resize with premultiplied alpha so edges don't pick up dark/white fringes.
    small = src.convert('RGBa').resize(size, Image.LANCZOS).convert('RGBA')

    alpha = small.getchannel('A').point(lambda a: 255 if a >= ALPHA_CUTOFF else 0)
    rgb = ImageEnhance.Color(small.convert('RGB')).enhance(SATURATION)
    rgb = ImageEnhance.Contrast(rgb).enhance(1.1)
    rgb = rgb.quantize(colors=PALETTE_COLORS, method=Image.MEDIANCUT, dither=Image.NONE).convert('RGB')

    out = rgb.convert('RGBA')
    out.putalpha(alpha)
    # Zero the colour of transparent pixels, like the bundled files.
    clear = Image.new('RGBA', out.size, (0, 0, 0, 0))
    out = Image.composite(out, clear, alpha)

    # Pad to the full 32px height, keeping the logo bottom-aligned like the bundled set.
    canvas = Image.new('RGBA', (out.width + 2 * margin, HEIGHT), (0, 0, 0, 0))
    canvas.paste(out, (margin, HEIGHT - out.height - margin))
    return canvas


def logo_urls(team):
    """Candidate logo URLs: the default one first, then the dark-background variant."""
    default, dark = [], []
    for logo in team.get('logos') or []:
        rel = logo.get('rel') or []
        (dark if 'dark' in rel else default).append(logo['href'])
    return default + dark


def dark_logo_url(team):
    """ESPN's dark-background variant, or None when the team has none."""
    for logo in team.get('logos') or []:
        if 'dark' in (logo.get('rel') or []):
            return logo['href']
    return None


def brightness(img):
    """Mean luma (0-255) of the visible pixels; near zero means invisible on an LED panel."""
    px = [p for p in img.getdata() if p[3]]
    if not px:
        return 0.0
    return sum(0.299 * r + 0.587 * g + 0.114 * b for r, g, b, _ in px) / len(px)


def best_logo(team, prefer_dark=False, margin=0):
    """Pixelate the first candidate that will actually show up on a black panel.

    prefer_dark uses ESPN's dark-background variant outright, for logos whose
    default art is bright enough to pass the brightness check but still loses a
    dark fill on the panel (see DARK_VARIANT_TEAMS).
    """
    urls = logo_urls(team)
    if prefer_dark:
        dark = dark_logo_url(team)
        if dark:
            urls = [dark] + [u for u in urls if u != dark]
    best, best_luma = None, -1.0
    for url in urls:
        resp = requests.get(url, timeout=15)
        resp.raise_for_status()
        img = pixelate(resp.content, margin)
        luma = brightness(img)
        if luma >= MIN_BRIGHTNESS or prefer_dark:
            return img
        if luma > best_luma:
            best, best_luma = img, luma
    if best is None:
        raise ValueError('no logo URL')
    return best


def _hex_rgb(value):
    value = (value or '').strip().lstrip('#')
    if len(value) != 6:
        return None
    try:
        return tuple(int(value[i:i + 2], 16) for i in (0, 2, 4))
    except ValueError:
        return None


def _luma(rgb):
    def channel(c):
        c /= 255
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (channel(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def _contrast(a, b):
    hi, lo = sorted((_luma(a), _luma(b)), reverse=True)
    return (hi + 0.05) / (lo + 0.05)


def blends_into(img, bg):
    """Share of visible pixels that are close to the background colour."""
    px = [p for p in img.getdata() if p[3]]
    if not px:
        return 0.0
    close = sum(1 for r, g, b, _ in px
                if ((r - bg[0]) ** 2 + (g - bg[1]) ** 2 + (b - bg[2]) ** 2) ** 0.5 < BG_CLOSE_DISTANCE)
    return close / len(px)


def outline(img, color):
    """Add a 1px outline around the visible shape (and inside its holes)."""
    w, h = img.size
    alpha = img.getchannel('A').load()
    out = Image.new('RGBA', (w, h), (0, 0, 0, 0))
    src = img.load()
    dst = out.load()
    for y in range(h):
        for x in range(w):
            if alpha[x, y]:
                dst[x, y] = src[x, y]
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (-1, -1), (1, -1), (-1, 1)):
                nx, ny = x + dx, y + dy
                if 0 <= nx < w and 0 <= ny < h and alpha[nx, ny]:
                    dst[x, y] = color + (255,)
                    break
    return out


def _edge_colour(img):
    """Mean colour of the visible pixels that touch transparency (the logo's rim)."""
    w, h = img.size
    px = img.load()
    rim = []
    for y in range(h):
        for x in range(w):
            if not px[x, y][3]:
                continue
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1)):
                nx, ny = x + dx, y + dy
                if not (0 <= nx < w and 0 <= ny < h) or not px[nx, ny][3]:
                    rim.append(px[x, y][:3])
                    break
    if not rim:
        return (0, 0, 0)
    return tuple(sum(c[i] for c in rim) // len(rim) for i in range(3))


def ensure_contrast(team, prefer_dark=False):
    """Build the logo, adding an outline when it would blend into the team's background.

    pixelweb paints each team's side of the scoreboard in ESPN's primary team colour,
    so a logo in that colour (Utah's red U) disappears. The bundled logos avoid this
    with a baked-in dark outline; do the same for the ones that need it.
    """
    bg = _hex_rgb(team.get('color'))
    img = best_logo(team, prefer_dark)
    if bg is None or blends_into(img, bg) < BG_CLOSE_SHARE:
        return img
    # Rebuild a little smaller so the outline still fits in 32px, then outline in
    # whichever of white / black / the team's alternate colour stands out most.
    img = best_logo(team, prefer_dark, margin=1)
    candidates = [(255, 255, 255), (0, 0, 0)]
    alt = _hex_rgb(team.get('alternateColor'))
    if alt:
        candidates.append(alt)
    edge = _edge_colour(img)
    # The outline has to stand out from the background and from the logo's own rim.
    color = max(candidates, key=lambda c: min(_contrast(c, bg), _contrast(c, edge)))
    return outline(img, color)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument('league', choices=sorted(ESPN_SPORTS))
    parser.add_argument('--out', default=os.path.join('pixelcade-runtime', 'sports'),
                        help='sports logo root (default: pixelcade-runtime/sports)')
    parser.add_argument('--only', help='comma-separated abbreviations to build (case-insensitive)')
    parser.add_argument('--force', action='store_true', help='overwrite existing files')
    parser.add_argument('--preview', help='also write a scaled contact sheet PNG here')
    args = parser.parse_args()

    only = {a.strip().lower() for a in args.only.split(',')} if args.only else None
    dest = os.path.join(args.out, args.league)
    os.makedirs(dest, exist_ok=True)

    built, skipped, failed = [], 0, []
    for team in fetch_teams(args.league):
        abbr = (team.get('abbreviation') or '').strip().lower()
        if not abbr or (only and abbr not in only):
            continue
        path = os.path.join(dest, f'{abbr}.png')
        if os.path.exists(path) and not args.force:
            skipped += 1
            continue
        try:
            prefer_dark = abbr in DARK_VARIANT_TEAMS.get(args.league, ())
            ensure_contrast(team, prefer_dark).save(path, optimize=True)
            built.append((abbr, path))
        except Exception as e:
            failed.append((abbr, str(e)))

    print(f'{args.league}: built {len(built)}, skipped {skipped} existing, failed {len(failed)}')
    for abbr, err in failed:
        print(f'  failed {abbr}: {err}', file=sys.stderr)

    if args.preview and built:
        cell, cols = 38 * 4, 8
        rows = (len(built) + cols - 1) // cols
        sheet = Image.new('RGBA', (cols * cell, rows * 36 * 4), (0, 0, 0, 255))
        for i, (_, path) in enumerate(built):
            im = Image.open(path)
            big = im.resize((im.width * 4, im.height * 4), Image.NEAREST)
            sheet.paste(big, ((i % cols) * cell, (i // cols) * 36 * 4), big)
        sheet.save(args.preview)
        print(f'preview: {args.preview}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
