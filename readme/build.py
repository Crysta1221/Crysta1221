#!/usr/bin/env python3
"""Rebuild SVG assets in assets/ and generated blocks in README.md for Crysta1221.

Usage:
  python readme/build.py [--data DIR]
    --data DIR   Read github.json from DIR instead of querying GitHub APIs.

Runs on Python 3 standard library only.
"""
import argparse
import html
import json
import os
import re
import shutil
import sys
import tempfile
import time
import urllib.request
import xml.etree.ElementTree as ET

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
HERE = os.path.join(ROOT, 'readme')
ASSETS = os.path.join(ROOT, 'assets')
USER = 'Crysta1221'
MAX_BYTES = 260_000
RX = 8
W = 840

GENERATED = re.compile(
    r'^(hero|footer|github|commits|timeline|skills|projects|tile-.+)-(dark|light)\.svg$'
)

# Catppuccin Macchiato (dark) / Latte (light) + Matcha Green accent from crystaworld.dev
THEMES = {
    'dark': dict(
        paper='#151724',
        card='#1e2030',
        muted='#282b3e',
        fg='#cad3f5',
        label='#b0b9dc',
        sub='#9aa4c7',
        subtle='#7d86a8',
        line='#272b3f',
        strong='#353a52',
        accent='#a6da95',
    ),
    'light': dict(
        paper='#eff1f5',
        card='#e5e8ef',
        muted='#d9dde7',
        fg='#2e3145',
        label='#4c4f69',
        sub='#5c5f77',
        subtle='#6c6f85',
        line='#d5d9e4',
        strong='#bec3d1',
        accent='#2a7019',
    ),
}

EXCLUDED_LANGS = {'Jupyter Notebook', 'TeX', 'mcfunction', 'HTML', 'CSS'}

with open(os.path.join(HERE, 'glyphs.json'), encoding='utf-8') as _gf:
    GLYPHS = json.load(_gf)
with open(os.path.join(HERE, 'content.json'), encoding='utf-8') as _cf:
    CONTENT = json.load(_cf)
with open(os.path.join(HERE, 'embeds.json'), encoding='utf-8') as _ef:
    EMBEDS = json.load(_ef)

GH = None


class Stop(Exception):
    """Abort rebuild without touching existing files."""


# ---- HTTP & Public-Only GitHub Fetchers ----
def get(url, body=None):
    headers = {'User-Agent': f'{USER}-README-Builder'}
    if url.startswith('https://api.github.com/'):
        headers['Accept'] = 'application/vnd.github+json'
        token = os.environ.get('GITHUB_TOKEN')
        if token:
            headers['Authorization'] = f'Bearer {token}'
    data = json.dumps(body).encode('utf-8') if body is not None else None
    if data is not None:
        headers['Content-Type'] = 'application/json'

    last_err = None
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, data=data, headers=headers)
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.read().decode('utf-8')
        except Exception as exc:
            last_err = exc
            if attempt < 2:
                time.sleep(2 * (attempt + 1))
    raise Stop(f'Failed to fetch {url}: {last_err}')


def api(path):
    return json.loads(get('https://api.github.com/' + path))


def graphql(query, **variables):
    res = json.loads(get('https://api.github.com/graphql', dict(query=query, variables=variables)))
    if res.get('errors'):
        raise Stop(f"GraphQL error: {res['errors']}")
    return res['data']


def contributions():
    page = get(f'https://github.com/users/{USER}/contributions')
    dates = {
        v: k
        for k, v in re.findall(
            r'data-date="(\d{4}-\d{2}-\d{2})" id="(contribution-day-component-\d+-\d+)"', page
        )
    }
    days = {}
    for target, text in re.findall(
        r'<tool-tip[^>]*for="(contribution-day-component-\d+-\d+)"[^>]*>([^<]*)</tool-tip>', page
    ):
        if target in dates:
            m = re.match(r'([\d,]+) contributions?', text.strip())
            days[dates[target]] = int(m[1].replace(',', '')) if m else 0
    if not days:
        raise Stop('Could not parse contribution calendar HTML')
    return dict(sorted(days.items()))


def languages():
    """Strictly PUBLIC non-fork repositories only (privacy: PUBLIC)."""
    if not os.environ.get('GITHUB_TOKEN'):
        fallback = os.path.join(HERE, 'data', 'github.json')
        if os.path.exists(fallback):
            with open(fallback, encoding='utf-8') as f:
                return json.load(f)['languages']
        raise Stop('GITHUB_TOKEN required for GraphQL language shares (or pass --data readme/data)')

    q = (
        'query($login:String!){user(login:$login){'
        'repositories(first:100,ownerAffiliations:OWNER,isFork:false,privacy:PUBLIC){'
        'nodes{languages(first:10,orderBy:{field:SIZE,direction:DESC}){edges{size node{name}}}}}}}'
    )
    data = graphql(q, login=USER)
    totals = {}
    for repo in data['user']['repositories']['nodes']:
        for edge in repo['languages']['edges']:
            name = edge['node']['name']
            if name not in EXCLUDED_LANGS:
                totals[name] = totals.get(name, 0) + edge['size']
    top = sorted(totals.items(), key=lambda kv: (-kv[1], kv[0]))[:5]
    if not top:
        raise Stop('Could not compute public repository languages')
    s = sum(v for _, v in top)
    return [dict(name=k, share=round(v / s, 4)) for k, v in top]


def search_count(q):
    return api('search/issues?per_page=1&q=' + q.replace(' ', '+'))['total_count']


def public_comments():
    query = """query($login:String!, $cursor:String) {
      user(login:$login) {
        issueComments(first:100, after:$cursor) {
          nodes { repository { visibility } }
          pageInfo { hasNextPage endCursor }
        }
      }
    }"""
    cursor, count = None, 0
    while True:
        page = graphql(query, login=USER, cursor=cursor)['user']['issueComments']
        count += sum(node['repository']['visibility'] == 'PUBLIC' for node in page['nodes'])
        if not page['pageInfo']['hasNextPage']:
            return count
        cursor = page['pageInfo']['endCursor']


def stats_and_pinned():
    commits = api(f'search/commits?per_page=1&q=author:{USER}')['total_count']
    merged = search_count(f'author:{USER} type:pr is:merged')
    all_repos = []
    page = 1
    while True:
        batch = api(f'users/{USER}/repos?per_page=100&type=owner&page={page}')
        all_repos.extend(r for r in batch if not r['private'])
        if len(batch) < 100:
            break
        page += 1
    own_repos = [r for r in all_repos if not r['fork']]
    pinned_meta = {
        r['name']: dict(stars=r['stargazers_count'], forks=r['forks_count'],
                        language=r['language'], description=r.get('description'), private=False)
        for r in own_repos if r['stargazers_count'] >= 5
    }
    total_stars = sum(r['stargazers_count'] for r in own_repos)
    st = dict(
        commits=dict(total=commits),
        reviewed=search_count(f'type:pr reviewed-by:{USER} is:public'),
        comments=public_comments(),
        forks_received=sum(r['forks_count'] for r in own_repos),
        repos=dict(total=len(all_repos), parts=[['Source', len(own_repos)], ['Forks', len(all_repos)-len(own_repos)]]),
        issues=dict(total=search_count(f'author:{USER} type:issue'), parts=[['Closed', search_count(f'author:{USER} type:issue is:closed')]]),
        prs=dict(total=search_count(f'author:{USER} type:pr'), parts=[['Merged', merged]]),
        stars=dict(total=total_stars),
    )
    return st, pinned_meta


def load(data_dir):
    global GH
    if data_dir:
        with open(os.path.join(data_dir, 'github.json'), encoding='utf-8') as f:
            raw = json.load(f)
        pinned_meta = raw.get('pinned_meta', {})
        GH = dict(
            user=raw['user'],
            days=raw['days'],
            total=raw['total'],
            languages=raw['languages'],
            stats2=raw['stats2'],
            pinned_meta=pinned_meta,
        )
    else:
        days = contributions()
        st, pinned_meta = stats_and_pinned()
        GH = dict(
            user=USER,
            days=days,
            total=sum(days.values()),
            languages=languages(),
            stats2=st,
            pinned_meta=pinned_meta,
        )


# ---- SVG Engine ----
def mix(a, b, t):
    ra = [int(a[i : i + 2], 16) for i in (1, 3, 5)]
    rb = [int(b[i : i + 2], 16) for i in (1, 3, 5)]
    return '#' + ''.join(f'{round(x + (y - x) * t):02x}' for x, y in zip(ra, rb))


class Svg:
    def __init__(s, h, theme, label, w=W):
        s.h = h
        s.w = w
        s.c = THEMES[theme] if isinstance(theme, str) else theme
        s.label = label
        s.defs = {}
        s.extra_defs = []
        s.body = []
        s.css = []
        s.motion = []
        s._cu_seq = 0
        s._cu_steps = set()

    def _g(s, ch, fam, wt):
        k = (ch, fam, wt)
        if k not in s.defs:
            g = GLYPHS[f'{fam}/{wt}'].get(ch)
            if g is None:
                raise Stop(f'Missing glyph {ch!r} in {fam}/{wt}')
            s.defs[k] = (f'g{len(s.defs)}', g[0], g[1])
        return s.defs[k]

    def width(s, text, size, fam='sans', wt=400, ls=0):
        return sum(s._g(ch, fam, wt)[2] + ls * 1000 for ch in text) * size / 1000

    def _glyph_group(s, text, x, y, size, fill, fam='sans', wt=400, ls=0, anchor='start'):
        if anchor == 'end':
            x -= s.width(text, size, fam, wt, ls)
        elif anchor == 'middle':
            x -= s.width(text, size, fam, wt, ls) / 2
        uses, cx = [], 0.0
        for ch in text:
            gid, d, adv = s._g(ch, fam, wt)
            if d:
                uses.append(f'<use href="#{gid}" x="{cx:.0f}"/>')
            cx += adv + ls * 1000
        el = f'<g fill="{fill}" transform="translate({x:.1f} {y:.1f}) scale({size / 1000:g})">{"".join(uses)}</g>'
        return el, x + cx * size / 1000

    def text(s, text, x, y, size, fill, fam='sans', wt=400, ls=0, anchor='start'):
        el, end_x = s._glyph_group(text, x, y, size, fill, fam=fam, wt=wt, ls=ls, anchor=anchor)
        s.body.append(el)
        return end_x

    def count_up(
        s,
        target,
        x,
        y,
        size,
        fill,
        decimals=0,
        suffix='',
        comma=True,
        fam='mono',
        wt=400,
        anchor='start',
        delay=0.15,
        dur=0.95,
    ):
        """Pure-CSS discrete frame count-up reel inside a clipPath (works inside GitHub <img> SVGs).
        Resting position (translateY(0)) is the final number so reduced-motion & static viewers see the exact figure.
        """
        n_steps = 15
        step_h = round(size * 1.45)
        s._cu_seq += 1
        cid = f'cu{s._cu_seq}'

        def fmt(val):
            if decimals > 0:
                num_s = f'{val:.{decimals}f}'
            else:
                iv = round(val)
                num_s = f'{iv:,}' if comma else str(iv)
            return num_s + suffix

        frames = []
        for k in range(n_steps):
            t = k / n_steps
            eased = 1.0 - (1.0 - t) ** 2.4
            frames.append(fmt(target * eased))
        frames.append(fmt(target))  # index n_steps = exact final value

        max_w = max(s.width(txt, size, fam=fam, wt=wt) for txt in frames)
        if anchor == 'end':
            cx = x - max_w - 6
        elif anchor == 'middle':
            cx = x - max_w / 2 - 6
        else:
            cx = x - 4
        cy = y - size * 0.96
        ch = size * 1.24
        cw = max_w + 12

        s.extra_defs.append(
            f'<clipPath id="{cid}"><rect x="{cx:.1f}" y="{cy:.1f}" width="{cw:.1f}" height="{ch:.1f}"/></clipPath>'
        )

        # Put final value at dy=0; earlier frames at dy = (n_steps - k) * step_h below clip window
        items = []
        for k, txt in enumerate(frames):
            dy = (n_steps - k) * step_h
            el, _ = s._glyph_group(txt, x, y + dy, size, fill, fam=fam, wt=wt, anchor=anchor)
            items.append(el)

        if step_h not in s._cu_steps:
            s._cu_steps.add(step_h)
            total_shift = n_steps * step_h
            s.motion.append(
                f'@keyframes cu_{step_h}{{from{{transform:translateY(-{total_shift}px)}}to{{transform:translateY(0)}}}}'
            )

        anim_style = f'animation:cu_{step_h} {dur:.2f}s steps({n_steps},end) {delay:.2f}s both'
        s.body.append(
            f'<g clip-path="url(#{cid})"><g style="{anim_style}">{"".join(items)}</g></g>'
        )

    def add(s, *parts):
        s.body.extend(parts)

    def svg(s):
        defs = ''.join(s.extra_defs) + ''.join(
            f'<path id="{gid}" d="{d}"/>' for gid, d, _ in s.defs.values() if d
        )
        css = ''.join(s.css)
        if s.motion:
            css += '@media (prefers-reduced-motion:no-preference){' + ''.join(s.motion) + '}'
        return (
            f'<svg xmlns="http://www.w3.org/2000/svg" width="{s.w}" height="{s.h}" '
            f'viewBox="0 0 {s.w} {s.h}" role="img" aria-label="{html.escape(s.label)}">'
            + (f'<style>{css}</style>' if css else '')
            + f'<defs>{defs}</defs>'
            + ''.join(s.body)
            + '</svg>\n'
        )


def panel(s, fill_key='paper'):
    c = s.c
    s.add(
        f'<rect width="{s.w}" height="{s.h}" rx="{RX}" fill="{c[fill_key]}"/>'
        f'<rect x="0.5" y="0.5" width="{s.w - 1}" height="{s.h - 1}" rx="{RX - 0.5}" '
        f'fill="none" stroke="{c["line"]}"/>'
    )


def patch_panel_height(s, h, fill_key='paper'):
    s.h = h
    c = s.c
    s.body[0] = (
        f'<rect width="{s.w}" height="{s.h}" rx="{RX}" fill="{c[fill_key]}"/>'
        f'<rect x="0.5" y="0.5" width="{s.w - 1}" height="{s.h - 1}" rx="{RX - 0.5}" '
        f'fill="none" stroke="{c["line"]}"/>'
    )


def sec_head(s, y, title, pad=32):
    c = s.c
    s.add(f'<rect x="{pad}" y="{y}" width="8" height="54" rx="4" fill="{c["accent"]}"/>')
    s.text(title, pad + 24, y + 42, 44, c['fg'], fam='round', wt=700, ls=-0.02)


def sub_head(s, y, title, rule=True):
    c = s.c
    if rule:
        s.add(f'<rect x="32" y="{y - 40}" width="{W - 64}" height="1" fill="{c["line"]}"/>')
    s.text(title, 32, y, 26, c['label'], fam='round', wt=500)


# ---- 1. Hero (ONLY Avatar + Name + Roles, pure opacity fade-in, zero extra info) ----
def band_hero(theme):
    c = THEMES[theme]
    hero = CONTENT['hero']
    roles_str = ' | '.join(hero['roles'])
    alt = f"{hero['displayName']} — {roles_str}"
    s = Svg(164, c, alt)
    panel(s, 'paper')

    s.add('<g class="fade">')
    cx, cy, r = 84, 82, 46
    s.extra_defs.append(f'<clipPath id="av-clip"><circle cx="{cx}" cy="{cy}" r="{r}"/></clipPath>')
    s.add(
        f'<image href="{EMBEDS["avatar"]}" x="{cx - r}" y="{cy - r}" '
        f'width="{r * 2}" height="{r * 2}" preserveAspectRatio="xMidYMid slice" clip-path="url(#av-clip)"/>'
    )

    nx = 156
    s.text(hero['displayName'], nx, 75, 42, c['fg'], fam='round', wt=700, ls=-0.01)

    rx = float(nx)
    for idx, role in enumerate(hero['roles']):
        if idx:
            rx = s.text('  |  ', rx, 113, 23, c['subtle'], fam='round', wt=500)
        rx = s.text(role, rx, 113, 24, c['label'], fam='round', wt=500)
    s.add('</g>')

    # Pure opacity fade-in (no CSS transform on scaled SVG groups)
    s.motion.append('@keyframes fadeIn{from{opacity:0}to{opacity:1}}.fade{animation:fadeIn .55s ease-out both}')
    return s


# ---- 2. GitHub (Contributions + Languages + 3x2 Count-Up Stat Cards + Weekday Rhythm) ----
def draw_contrib(s, top, hmax=116, anim=False):
    c = s.c
    days = list(GH['days'].items())
    weeks = [days[i : i + 7] for i in range(0, len(days), 7)]
    sums = [sum(n for _, n in w) for w in weeks]
    peak = max(sums) if any(sums) else 1
    pitch, bw, base = (W - 64) / len(weeks), 9, top + hmax
    s.add(f'<rect x="32" y="{base}" width="{W - 64}" height="1" fill="{c["line"]}"/>')
    tone = mix(c['muted'], c['accent'], 0.75)
    for i, n in enumerate(sums):
        if n:
            h = max(2.5, hmax * n / peak)
            a = f' class="gy" style="animation-delay:{i * 0.012:.3f}s"' if anim else ''
            s.add(
                f'<rect{a} x="{32 + i * pitch + (pitch - bw) / 2:.1f}" '
                f'y="{base - h:.1f}" width="{bw}" height="{h:.1f}" rx="2" fill="{tone}"/>'
            )
    prev = None
    for i, w in enumerate(weeks):
        m = int(w[0][0][5:7])
        if prev is not None and m != prev:
            s.text(
                str(m),
                32 + i * pitch + (pitch - s.width(str(m), 24, 'mono')) / 2,
                base + 38,
                24,
                c['subtle'],
                fam='mono',
            )
        prev = m
    return base + 38


# Colors from github-linguist/linguist, lib/linguist/languages.yml.
with open(os.path.join(HERE, 'language-colors.json'), encoding='utf8') as f:
    COLORS = json.load(f)


def stack_bar(s, y, shares, tones, t0=None):
    x = 32.0
    nz = [(v, t) for v, t in zip(shares, tones) if v > 0]
    for i, (v, t) in enumerate(nz):
        w = (W - 64) * v
        a = f' class="gx" style="animation-delay:{t0 + i * 0.08:.2f}s"' if t0 is not None else ''
        gap = 2 if i < len(nz) - 1 else 0
        s.add(f'<rect{a} x="{x:.1f}" y="{y}" width="{max(w - gap, 2):.1f}" height="12" rx="2" fill="{t}"/>')
        x += w


def draw_langs(s, y, dark, t0=None):
    c = s.c
    langs = GH['languages']
    tones = [COLORS.get(l['name'], c['sub']) for l in langs]
    stack_bar(s, y, [l['share'] for l in langs], tones, t0)
    rows_per_col = (len(langs) + 1) // 2
    for i, (l, t) in enumerate(zip(langs, tones)):
        col, row = i // rows_per_col, i % rows_per_col
        x0, x1, ry = 32 + col * 408, 32 + col * 408 + 368, y + 38 + row * 48
        if row:
            s.add(f'<rect x="{x0}" y="{ry}" width="368" height="1" fill="{c["line"]}"/>')
        s.add(f'<rect x="{x0}" y="{ry + 16}" width="15" height="15" rx="3" fill="{t}"/>')
        s.text(l['name'], x0 + 28, ry + 34, 27, c['fg'])
        s.text(f"{l['share'] * 100:.1f}%", x1, ry + 34, 27, c['label'], fam='mono', anchor='end')
    return y + 38 + rows_per_col * 48


def compute_activity_metrics():
    days_sorted = sorted(GH['days'].items())
    last_365 = days_sorted[-365:]
    total_365 = sum(v for _, v in last_365)
    active_days = sum(1 for _, v in last_365 if v > 0)
    active_pct = (active_days / len(last_365) * 100) if last_365 else 0.0
    _, peak_val = max(days_sorted, key=lambda kv: kv[1])

    best_streak = cur = 0
    for _, v in days_sorted:
        if v > 0:
            cur += 1
            best_streak = max(best_streak, cur)
        else:
            cur = 0

    avg_active = (total_365 / active_days) if active_days else 0.0
    st = GH['stats2']
    merged_prs = next((v for k, v in st['prs']['parts'] if k == 'Merged'), st['prs']['total'])
    closed = dict(st['issues']['parts'])['Closed']
    repos = dict(st['repos']['parts'])
    cards = [
        ('Active Days', active_days, 0, '', f'of {len(last_365)} days'),
        ('Repositories', st['repos']['total'], 0, '', f"{repos['Source']} original / {repos['Forks']} forks"),
        ('Pull Requests', st['prs']['total'], 0, '', f'{merged_prs} merged'),
        ('Issues', st['issues']['total'], 0, '', f'{closed} closed'),
        ('Longest Streak', best_streak, 0, 'd', 'consecutive days'),
        ('Busiest Day', peak_val, 0, '', 'peak single-day output'),
        ('Active Pace', round(avg_active, 1), 1, '', 'contribs / active day'),
        ('Public Commits', st['commits']['total'], 0, '', 'across public repos'),
        ('Stars', st['stars']['total'], 0, '', 'on original repos'),
        ('Forks Received', st['forks_received'], 0, '', 'of original repos'),
        ('PRs Reviewed', st['reviewed'], 0, '', 'distinct public PRs'),
        ('Comments', st['comments'], 0, '', 'on issues and PRs'),
    ]
    shares = {
        'Active Days': active_pct / 100 if last_365 else None,
        'Pull Requests': merged_prs / st['prs']['total'] if st['prs']['total'] else None,
        'Issues': closed / st['issues']['total'] if st['issues']['total'] else None,
        'Repositories': repos['Source'] / st['repos']['total'] if st['repos']['total'] else None,
    }
    return cards, shares


def draw_activity_stats(s, y):
    c = s.c
    cards, shares = compute_activity_metrics()
    cols, ch, gx, gy = 2, 130, 16, 14
    cw = (W - 64 - gx * (cols - 1)) // cols
    pad, bar = 22, 150
    inner = cw - 2 * pad

    for idx, (label, num_val, dec, sfx, sub_txt) in enumerate(cards):
        row, col = divmod(idx, cols)
        x0 = 32 + col * (cw + gx)
        y0 = y + row * (ch + gy)
        left, right = x0 + pad, x0 + cw - pad
        s.add(f'<rect x="{x0}" y="{y0}" width="{cw}" height="{ch}" rx="14" '
              f'fill="{c["card"]}" stroke="{c["line"]}"/>')
        s.text(label, left, y0+34, 23, c['label'], fam='round', wt=500)
        share = shares.get(label)
        number = f'{num_val:,.{dec}f}' + sfx
        room = inner - (bar + 20 if share is not None else 0)
        size = min(38, room / s.width(number, 1, fam='mono'))
        s.count_up(num_val, left, y0+80, size, c['fg'], decimals=dec,
                   suffix=sfx, delay=0.35 + idx * 0.08, dur=0.90)
        if share is not None:
            share = max(0, min(share, 1))
            s.text(f'{share:.1%}', right, y0+62, 20, c['accent'], wt=500, anchor='end')
            for length, color in [(bar, c['strong']), (bar*share, c['accent'])]:
                if length:
                    s.add(f'<rect x="{right-bar}" y="{y0+72}" width="{length:.2f}" height="8" rx="4" fill="{color}"/>')
        caption_size = min(20, inner / s.width(sub_txt, 1))
        s.text(sub_txt, left, y0+110, caption_size, c['sub'])

    rows = (len(cards) + cols - 1) // cols
    return y + rows * (ch + gy) - gy + 20


GROW = (
    '@keyframes gy{from{transform:scaleY(0)}}'
    '@keyframes gx{from{transform:scaleX(0)}}'
    '.gy{transform-box:fill-box;transform-origin:50% 100%;animation:gy .5s cubic-bezier(.2,0,0,1) both}'
    '.gx{transform-box:fill-box;transform-origin:0 50%;animation:gx .45s cubic-bezier(.2,0,0,1) both}'
)


def band_github(theme):
    s = Svg(3000, THEMES[theme], f"GitHub — {GH['total']:,} contributions in the last year")
    panel(s, 'paper')
    dark = theme == 'dark'
    sec_head(s, 26, 'GitHub')
    sub_head(s, 126, 'Contributions in the last year', rule=False)
    s.count_up(GH['total'], W - 32, 126, 28, s.c['fg'], anchor='end', delay=0.15, dur=0.95)
    y = draw_contrib(s, 154, hmax=116, anim=True)
    sub_head(s, y + 72, 'Top languages')
    y = draw_langs(s, y + 98, dark, t0=0.70)
    sub_head(s, y + 72, 'Activity')
    y = draw_activity_stats(s, y + 94)
    patch_panel_height(s, y + 12, 'paper')
    s.motion.append(GROW)
    return s


# Works shares one background across separate repository links.
def band_projects_head(theme):
    c = THEMES[theme]
    s = Svg(108, c, 'Works')
    s.add(f'<rect width="{W}" height="130" rx="{RX}" fill="{c["paper"]}"/>')
    sec_head(s, 26, 'Works')
    return s


def fit_description(s, text, size, width):
    # Reserve one em for characters missing from the bundled font.
    widths = [s.width(ch, size) if ch in GLYPHS['sans/400'] else size for ch in text]
    if sum(widths) <= width:
        return text
    budget = width - s.width('...', size)
    for i, advance in enumerate(widths):
        if advance > budget:
            prefix = text[:i].rstrip()
            if text[i] != ' ' and ' ' in prefix and not text[i-1].isspace():
                prefix = prefix.rsplit(' ', 1)[0]
            return prefix.rstrip(' .') + '...'
        budget -= advance
    return text


def tile(theme, it, side=None):
    c = THEMES[theme]
    pm = GH['pinned_meta'][it['name']]
    if pm.get('private'):
        raise Stop(f"Refusing to render private repository: {it['name']}")
    w = W // 2 if side else W
    h = (218 if side else 228) if it['last'] else (202 if side else 212)
    x = 8 if side == 'right' else 32
    width = w - (40 if side else 64)
    name = it['name']
    s = Svg(h, c, name, w=w)
    offset = -w if side == 'right' else 0
    s.add(f'<rect x="{offset}" y="-20" width="{W}" height="{h+20 if it["last"] else h+40}" rx="{RX}" fill="{c["paper"]}"/>')
    lang = pm.get('language')
    color = COLORS.get(lang, c['sub'])
    u, v = x+24, x+width-24
    bg = mix(c['paper'], color, .115)
    s.add(f'<rect x="{x}" width="{width}" height="{186 if side else 196}" rx="26" fill="{bg}"/>')
    end = u-18
    if lang:
        s.add(f'<circle cx="{u+6}" cy="36" r="7" fill="{color}"/>')
        end = s.text(lang,u+20,43,min(20, 190/s.width(lang,1,wt=500)),mix(c['fg'],color,.24),wt=500)
    s.add(f'<path transform="translate({end+30} 36)" fill="{c["label"]}" d="M0 -11L3 -4L11 -3L5 2L7 10L0 6L-7 10L-5 2L-11 -3L-3 -4Z"/>')
    s.text(str(pm['stars']),end+47,43,20,c['label'],wt=500)
    s.add(f'<path transform="translate({v-16} 28)" d="M0 16L16 0M1 0H16V15" fill="none" stroke="{c["fg"]}" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round"/>')
    available = v-u
    size = min(30 if side else 40, available*.94/s.width(name,1,wt=500,ls=-0.02))
    s.text(name,u,110 if side else 113,size,c['fg'],wt=500,ls=-0.02)
    desc = it['category']
    if desc:
        size = 20 if side else 23
        label = fit_description(s, desc, size, available)
        y = 151 if side else 156
        if all(ch in GLYPHS['sans/400'] for ch in label):
            s.text(label, u, y, size, c['label'])
        else:
            s.add(f'<text x="{u}" y="{y}" font-family="sans-serif" font-size="{size}" '
                  f'fill="{c["label"]}">{html.escape(label)}</text>')
    return s


# ---- Skills ----
# Curated once from public repositories. Builds keep this selection fixed.
SKILL_ROWS = [
    ('Languages', '#8aadf4', '#315ba2', [
        ('ts', 'TypeScript'), ('js', 'JavaScript'), ('rust', 'Rust'),
        ('python', 'Python'), ('kotlin', 'Kotlin'), ('c', 'C')]),
    ('Frontend', '#c6a0f6', '#7440a2', [
        ('react', 'React'), ('nextjs', 'Next.js'), ('vue', 'Vue'),
        ('nuxtjs', 'Nuxt'), ('tailwind', 'Tailwind'), ('vite', 'Vite')]),
    ('Runtime & tools', '#a6da95', '#326b36', [
        ('nodejs', 'Node.js'), ('discordjs', 'Discord.js'), ('tauri', 'Tauri'),
        ('bash', 'Bash'), ('docker', 'Docker'), ('git', 'Git')]),
]


def band_skills(theme):
    c = THEMES[theme]
    icons = {it['id']: it['svg'] for it in EMBEDS['skillicons'][theme]}
    names = [name for *_, items in SKILL_ROWS for _, name in items]
    s = Svg(108 + 172 * len(SKILL_ROWS) + 16, c, 'Skills: ' + ', '.join(names))
    panel(s)
    sec_head(s, 26, 'Skills')
    for row, (title, dark, light, items) in enumerate(SKILL_ROWS):
        y = 108 + 172 * row
        tone = dark if theme == 'dark' else light
        bg = mix(c['paper'], tone, .075)
        s.add(f'<rect x="32" y="{y}" width="{W-64}" height="156" rx="22" fill="{bg}"/>')
        s.text(title, 54, y+35, 23, tone, wt=500)
        step = (W-80)/len(items)
        for col, (key, label) in enumerate(items):
            cx = 40 + (col+.5)*step
            s.add(re.sub(
                r'^<svg\b[^>]*>',
                f'<svg x="{cx-29:.1f}" y="{y+52}" width="58" height="58" viewBox="0 0 256 256" fill="none">',
                icons[key], count=1))
            size = min(18, (step-8)/s.width(label, 1))
            s.text(label, cx, y+137, size, c['fg'], anchor='middle')
    return s


# ---- Build Orchestration ----
def slug(name):
    return name.lower()


def grid():
    items = [(name, pm) for name, pm in GH['pinned_meta'].items()
             if pm.get('private') is False and not pm.get('fork') and pm['stars'] >= 5]
    items.sort(key=lambda pair: (-pair[1]['stars'], pair[0].lower()))
    for i, (name, pm) in enumerate(items):
        text = ' '.join((pm.get('description') or '').split())
        side = None if i == 0 and len(items)%2 else ('left' if (len(items)-i)%2 == 0 else 'right')
        yield dict(name=name, category=text, url=f'https://github.com/{USER}/{name}',
                   last=i >= len(items)-2 if side else len(items)==1), side


SOCIALS = [
    ('Website', 'globe', 'https://crystaworld.dev'),
    ('X', 'x', 'https://x.com/cr1sta_dev'),
    ('Qiita', 'qiita', 'https://qiita.com/Crysta1221'),
]

SUPPORT = [
    ('GitHub Sponsors', 'sponsors', 'https://github.com/sponsors/Crysta1221'),
    ('Coffee', 'ko-fi', 'https://ko-fi.com/cr1sta_dev'),
]


def social_images(theme, title, group, links):
    c = THEMES[theme]
    head = Svg(104, c, title)
    head.add(f'<rect width="{W}" height="126" rx="{RX}" fill="{c["paper"]}"/>')
    sec_head(head, 26, title)
    yield group, head
    for i, (label, icon, _) in enumerate(links):
        s = Svg(100, c, label, w=W // len(links))
        fg = c['fg']
        s.add(f'<rect x="{-i*s.w}" y="-20" width="{W}" height="120" rx="{RX}" fill="{c["paper"]}"/>')
        left = 24 if i == 0 else 3
        right = s.w - (24 if i == len(links)-1 else 3)
        a = 34 if i == 0 else 9
        b = 34 if i == len(links)-1 else 9
        s.add(f'<path fill="{mix(c["paper"], c["fg"], .14)}" d="M{left+a} 0H{right-b}'
              f'a{b} {b} 0 0 1 {b} {b}V{68-b}a{b} {b} 0 0 1 -{b} {b}H{left+a}'
              f'a{a} {a} 0 0 1 -{a} -{a}V{a}a{a} {a} 0 0 1 {a} -{a}Z"/>')
        x = (left + right - s.width(label, 24, wt=500) - 38) / 2
        with open(os.path.join(ASSETS, f'icon-{icon}.svg'), encoding='utf-8') as f:
            paths = f.read().split('>', 1)[1].split('</svg>')[0]
        s.add(f'<g transform="translate({x} 20) scale(1.16667)">' + paths.replace('#7d86a8', fg) + '</g>')
        s.text(label, x + 38, 43, 24, fg, wt=500)
        yield 'social-' + icon, s


def images():
    out = {}
    for t in THEMES:
        for title, group, links in [('Socials', 'socials', SOCIALS), ('Support Me', 'support', SUPPORT)]:
            for name, image in social_images(t, title, group, links):
                out[f'{name}-{t}.svg'] = image
        out[f'hero-{t}.svg'] = band_hero(t)
        out[f'github-{t}.svg'] = band_github(t)
        out[f'projects-{t}.svg'] = band_projects_head(t)
        for it, side in grid():
            out[f"tile-{slug(it['name'])}-{t}.svg"] = tile(t, it, side)
        out[f'skills-{t}.svg'] = band_skills(t)
    return {k: v.svg() for k, v in out.items()}


def pic(base, alt, href=None, columns=1):
    width = f"{90 // columns}%"
    # Top alignment removes the inline text descender gap between linked SVG slices.
    align = ' align="top"' if base.startswith(('projects', 'tile-', 'social', 'support')) else ''
    p = (
        f'<picture><source media="(prefers-color-scheme: dark)" srcset="assets/{base}-dark.svg">'
        f'<img src="assets/{base}-light.svg" width="{width}"{align} alt="{html.escape(alt)}"></picture>'
    )
    return f'<a href="{href}">{p}</a>' if href else p


def blocks():
    site = CONTENT['site']
    hero = CONTENT['hero']
    hero_alt = f"{hero['displayName']} — {' | '.join(hero['roles'])}"

    # Odd counts use a full-width first project.
    works_lines = [pic('projects', 'Works')]
    half_row = []
    for it, side in grid():
        pm = GH['pinned_meta'][it['name']]
        detail = f" — {it['category']}" if it['category'] else ""
        alt = f"{it['name']}{detail} ({pm['stars']} stars)"
        tag = pic('tile-' + slug(it['name']), alt, it['url'], columns=2 if side else 1)
        if side:
            half_row.append(tag)
        else:
            works_lines.append(tag)
    if half_row:
        works_lines.append(''.join(half_row))

    return dict(
        hero=pic('hero', hero_alt, site['url']),
        github=pic('github', f"GitHub — {GH['total']:,} contributions in the last year"),
        projects=''.join(works_lines) if len(works_lines)>1 else '',
        skills=pic('skills', 'Skills: ' + ', '.join(name for *_, items in SKILL_ROWS for _, name in items)),
        socials=pic('socials', 'Socials') + ''.join(
            pic('social-' + icon, label, url, columns=3) for label, icon, url in SOCIALS
        ) + '\n\n' + pic('support', 'Support Me') + ''.join(
            pic('social-' + icon, label, url, columns=2) for label, icon, url in SUPPORT
        ),
    )


def fill(readme, parts):
    for name, body in parts.items():
        pat = re.compile(rf'(<!-- {name}:start -->)\n?.*?\n?(<!-- {name}:end -->)', re.S)
        if len(pat.findall(readme)) != 1:
            raise Stop(f'README.md must contain exactly one <!-- {name}:start --> / <!-- {name}:end --> pair')
        if body:
            body = '\n\n'.join(f'<p align="center">{part}</p>' for part in body.split('\n\n'))
        inner = f'\n{body}\n' if body else '\n'
        readme = pat.sub(lambda m: m[1] + inner + m[2], readme)
    return readme


def main():
    ap = argparse.ArgumentParser(description=__doc__.split('\n')[0])
    ap.add_argument('--data', help='Directory containing github.json snapshot for offline builds')
    args = ap.parse_args()
    try:
        load(args.data)
        svgs = images()
        readme_path = os.path.join(ROOT, 'README.md')
        with open(readme_path, encoding='utf-8') as rf:
            readme = fill(rf.read(), blocks())
        for name, text in svgs.items():
            size = len(text.encode('utf-8'))
            if size > MAX_BYTES:
                raise Stop(f'{name} exceeds {MAX_BYTES:,} bytes ({size:,} bytes)')
            ET.fromstring(text)
    except Stop as exc:
        sys.exit(f'Aborted without writing files: {exc}')

    os.makedirs(ASSETS, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        for name, text in svgs.items():
            with open(os.path.join(tmp, name), 'w', encoding='utf-8') as f:
                f.write(text)
        for name in os.listdir(ASSETS):
            if GENERATED.match(name) and name not in svgs:
                os.remove(os.path.join(ASSETS, name))
        for name in svgs:
            shutil.copyfile(os.path.join(tmp, name), os.path.join(ASSETS, name))

    with open(readme_path, 'w', encoding='utf-8') as wf:
        wf.write(readme)

    max_b = max(len(t.encode('utf-8')) for t in svgs.values())
    print(f'Generated {len(svgs)} SVG plates (max {max_b:,} bytes) and updated README.md')


if __name__ == '__main__':
    main()
