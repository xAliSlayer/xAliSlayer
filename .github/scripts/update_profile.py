#!/usr/bin/env python3
"""Regenerate the GitHub profile cards and weekly calendar from live GitHub data.

Runs daily via GitHub Actions (see .github/workflows/update-profile.yml).
Requires PROFILE_TOKEN: a token for the profile owner that can read all of
their repositories (including private ones). The default GITHUB_TOKEN cannot
see private repositories, so without this secret nothing is updated — by
design, to avoid silently publishing public-only numbers.

Methodology:
  * Stars / languages: sum over owned, non-fork repositories.
  * Authored commits / PRs / issues: search API over the trailing 365 days.
  * Repos contributed to: owned repos with >= 1 authored commit in the
    window, plus the external count from GraphQL repositoriesContributedTo.
  * Calendar totals, streak, daily counts and levels: public GitHub profile,
    including the partial current week. Active days use the latest 365 days.
  * The Ember Pulse AS signature (CSS keyframes + signature group) is
    transplanted from the current snake SVGs, so motion survives every run.
"""

import json
import os
import random
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from collections import defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from profile_calendar import fetch_calendar

ROOT = Path(__file__).resolve().parents[2]
ASSETS = ROOT / 'assets'
TOKEN = os.environ.get('PROFILE_TOKEN', '').strip()
if not TOKEN:
    print('PROFILE_TOKEN is empty; aborting without changes.', file=sys.stderr)
    sys.exit(2)

MONTHS_FULL = [None, 'January', 'February', 'March', 'April', 'May', 'June',
               'July', 'August', 'September', 'October', 'November', 'December']
MONTHS_ABBR = [None, 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
               'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']


def esc(text):
    return (str(text).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


def num(value):
    return f'{value:,}'


def month_day_year(d):
    return f'{MONTHS_FULL[d.month]} {d.day}, {d.year}'


def abbr(d):
    return MONTHS_ABBR[d.month]


def api(url, data=None, method='GET', *, label='GitHub data'):
    headers = {'Authorization': f'Bearer {TOKEN}',
               'Accept': 'application/vnd.github+json',
               'X-GitHub-Api-Version': '2022-11-28',
               'User-Agent': 'profile-updater'}
    body = None
    if data is not None:
        body = json.dumps(data).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    last_error = None
    for attempt in range(3):
        req = urllib.request.Request(url, data=body, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.load(resp)
        except urllib.error.HTTPError as exc:
            # The public Actions log must not include private repo URLs or response bodies.
            last_error = RuntimeError(f'GitHub API {exc.code} while reading {label}.')
            if exc.code not in (429, 500, 502, 503, 504) or attempt == 2:
                raise last_error from None
        except (urllib.error.URLError, TimeoutError):
            last_error = RuntimeError(f'GitHub request failed while reading {label}.')
            if attempt == 2:
                raise last_error from None
        time.sleep(2 ** attempt * 2)
    raise last_error


def paged(url):
    items, page = [], 1
    while True:
        sep = '&' if '?' in url else '?'
        batch = api(f'{url}{sep}per_page=100&page={page}')
        items.extend(batch)
        if len(batch) < 100:
            return items
        page += 1


def search_total(kind, query):
    url = f'https://api.github.com/search/{kind}?q=' + urllib.parse.quote(query)
    # GitHub can return a partial count with HTTP 200 when a search times out.
    for delay in (0, 2, 4):
        if delay:
            time.sleep(delay)
        result = api(url + '&per_page=1', label=f'{kind} search')
        if result.get('incomplete_results') is not True:
            break
    count = result.get('total_count')
    if result.get('incomplete_results') is not False or type(count) is not int or count < 0:
        raise RuntimeError(f'Incomplete or invalid {kind} search. Keeping published stats.')
    return count


def checked_repositories():
    expected = os.environ.get('GITHUB_REPOSITORY_OWNER') or os.environ.get('PROFILE_LOGIN', 'xAliSlayer')
    user = api('https://api.github.com/user', label='profile owner')
    if user['login'].casefold() != expected.casefold():
        raise RuntimeError('PROFILE_TOKEN does not belong to the profile owner.')

    owned = paged('https://api.github.com/user/repos?affiliation=owner')
    if any(r['owner']['id'] != user['id'] for r in owned) or len({r['id'] for r in owned}) != len(owned):
        raise RuntimeError('Unexpected owner or duplicate repository in the GitHub listing.')
    repos = [r for r in owned if not r['fork']]
    private = [r for r in repos if r['private']]
    if not private:
        raise RuntimeError('No private repositories visible. Check PROFILE_TOKEN repository access.')

    # Fine-grained tokens may omit the account-wide count. The last published
    # card gives us a rolling minimum even then. Review real deletions manually.
    card = ET.parse(ASSETS / 'languages-dark.svg')
    counts = [int(match[1]) for node in card.findall('.//{*}text')
              if (match := re.fullmatch(r'(\d+) owned repos', node.text or ''))]
    if len(counts) != 1 or counts[0] < 1:
        raise RuntimeError('Cannot verify the previously published repository count.')
    expected_private = user.get('owned_private_repos')
    if len(repos) < counts[0] or (expected_private is not None and
                                 sum(r['private'] for r in owned) < expected_private):
        raise RuntimeError('Repository coverage dropped. Check PROFILE_TOKEN or confirm a deletion.')

    # Metadata alone can list repos. The token's other read permissions apply
    # across its selection, so verify each on a private repository before search.
    sample = next((r for r in private if r['has_issues']), private[0])
    for endpoint, permission in [('branches', 'Contents'), ('issues', 'Issues'), ('pulls', 'Pull requests')]:
        result = api(f"{sample['url']}/{endpoint}?per_page=1", label=f'private {permission}')
        if not isinstance(result, list):
            raise RuntimeError(f'Cannot verify private {permission} access.')
    return user['login'], repos


def graphql(query, variables):
    res = api('https://api.github.com/graphql',
              data={'query': query, 'variables': variables}, method='POST')
    if res.get('errors'):
        raise RuntimeError('GraphQL errors: ' + json.dumps(res['errors'])[:500])
    return res['data']


# ---------------------------------------------------------------- dates
override = os.environ.get('PROFILE_SNAPSHOT_END', '').strip()
if override:
    stats_end = date.fromisoformat(override)
else:
    stats_end = datetime.now(timezone.utc).date() - timedelta(days=1)
stats_start = stats_end - timedelta(days=364)

# ---------------------------------------------------------------- fetch
LOGIN, repos = checked_repositories()
stars = sum(r['stargazers_count'] for r in repos)

lang_bytes = defaultdict(int)
for repo in repos:
    for name, size in api(repo['languages_url'], label='repository languages').items():
        lang_bytes[name] += size
lang_total = sum(lang_bytes.values())
if lang_total <= 0:
    raise RuntimeError('Language totals are empty.')
langs = sorted(lang_bytes.items(), key=lambda kv: (-kv[1], kv[0]))[:6]

rng = f'{stats_start.isoformat()}..{stats_end.isoformat()}'
commits = search_total('commits', f'author:{LOGIN} author-date:{rng}')
prs = search_total('issues', f'author:{LOGIN} type:pr created:{rng}')
issues = search_total('issues', f'author:{LOGIN} type:issue created:{rng}')
owned_active = 0
for repo in repos:
    count = search_total('commits', f"author:{LOGIN} repo:{repo['full_name']} author-date:{rng}")
    if count > commits:
        raise RuntimeError('A single repository exceeds the global commit count. Keeping published stats.')
    if count > 0:
        owned_active += 1

GRAPHQL = 'query($login: String!) { user(login: $login) { repositoriesContributedTo { totalCount } } }'
external = graphql(GRAPHQL, {'login': LOGIN})['user']['repositoriesContributedTo']
contributed = owned_active + external['totalCount']

# The public grid includes today. Keep repository searches on completed UTC days.
cal_days = fetch_calendar(LOGIN, datetime.now(timezone.utc).date())
cal_start, cal_end = cal_days[0][0], cal_days[-1][0]
total_contributions = sum(count for _, count, _ in cal_days)
active_days = sum(count > 0 for _, count, _ in cal_days[-365:])
streak = best_streak = 0
for _, count, _ in cal_days:
    streak = streak + 1 if count else 0
    best_streak = max(best_streak, streak)

# ---------------------------------------------------------------- activity card
CARD_THEMES = {
    'dark': {'bg': '#0e1825', 'stroke': '#2c3c50', 'line': '#26364a', 'title': '#f4f8ff',
             'label': '#bed0e3', 'sub': '#a4b9cf', 'gold': '#ffbd74', 'blue': '#82caff',
             'start': '#ff873c', 'end': '#ffe095', 'track': '#293c50', 'tint': '.09'},
    'light': {'bg': '#fcfdff', 'stroke': '#ccdbea', 'line': '#dce6f1', 'title': '#11263c',
              'label': '#36516b', 'sub': '#47627e', 'gold': '#a04b09', 'blue': '#1368aa',
              'start': '#c75707', 'end': '#f7aa33', 'track': '#dfe9f3', 'tint': '.065'},
}
ACTIVITY_ROWS = [
    ('M10 1.8 12.53 7l5.77.83-4.17 4.06.99 5.75L10 14.93l-5.13 2.71.99-5.75-4.17-4.06L7.46 7Z',
     'Total stars earned', lambda: num(stars)),
    ('M2 7V2.6M2 7h4.3M2.3 6.8A8 8 0 1 1 2.4 13M10 5.7v4.7l3.2 1.8',
     'Commits (1y)', lambda: num(commits)),
    ('M4 6v8m-2 2a2 2 0 1 0 4 0 2 2 0 1 0-4 0M2 4a2 2 0 1 0 4 0 2 2 0 1 0-4 0M14 16a2 2 0 1 0 4 0 2 2 0 1 0-4 0M16 14V7a3 3 0 0 0-3-3h-3m2.5-2.5L10 4l2.5 2.5',
     'Pull requests (1y)', lambda: num(prs)),
    ('M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M12 10a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
     'Issues opened (1y)', lambda: num(issues)),
    ('M3 15.7V4a2 2 0 0 1 2-2h11.5v12.3M3 15.7A1.7 1.7 0 0 1 4.7 17.4H6M3 15.7A1.7 1.7 0 0 1 4.7 14H16.5v3.5h-2.2M7 5.3v4M9 14v4.4l1.6-1.2 1.6 1.2V14',
     'Repos contributed to', lambda: num(contributed)),
]
GITHUB_MARK = (
    'M10.226 17.284c-2.965-.36-5.054-2.493-5.054-5.256 0-1.123.404-2.336 1.078-3.144'
    '-.292-.741-.247-2.314.09-2.965.898-.112 2.111.36 2.83 1.01.853-.269 1.752-.404 2.853-.404 '
    '1.1 0 1.999.135 2.807.382.696-.629 1.932-1.1 2.83-.988.315.606.36 2.179.067 2.942.72.854 '
    '1.101 2 1.101 3.167 0 2.763-2.089 4.852-5.098 5.234.763.494 1.28 1.572 1.28 2.807v2.336'
    'c0 .674.561 1.056 1.235.786 4.066-1.55 7.255-5.615 7.255-10.646C23.5 6.188 18.334 1 '
    '11.978 1 5.62 1 .5 6.188.5 12.545c0 4.986 3.167 9.12 7.435 10.669.606.225 1.19-.18 '
    '1.19-.786V20.63a2.9 2.9 0 0 1-1.078.224c-1.483 0-2.359-.808-2.987-2.313-.247-.607-.517-.966-1.034-1.033'
    '-.27-.023-.359-.135-.359-.27 0-.27.45-.471.898-.471.652 0 1.213.404 1.797 1.235.45.651.921.943 '
    '1.483.943.561 0 .92-.202 1.437-.719.382-.381.674-.718.944-.943'
)


def activity_title():
    return (f'Total stars earned {num(stars)}, authored commits (1y) {num(commits)}, '
            f'pull requests opened (1y) {num(prs)}, issues opened (1y) {num(issues)}, '
            f'repositories contributed to {num(contributed)}. '
            f'{active_days} active days in the year.')


# Static renderers and reduced-motion clients get the final values immediately.
def card_motion(chart_css):
    return ('<style>\n@media (prefers-reduced-motion: no-preference) {\n'
            '@keyframes reveal { from { opacity:0; transform:translateY(6px) } }\n'
            '.row { animation:reveal .48s cubic-bezier(.2,.7,.3,1) backwards }\n'
            f'{chart_css}\n}}\n</style>')


def card_header(t, title, heading, icon, accent, motion):
    return [
        '<svg xmlns="http://www.w3.org/2000/svg" width="410" height="264" viewBox="-4 -6 410 264" '
        'font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Arial,sans-serif" role="img" aria-labelledby="title">',
        f'<title id="title">{title}</title>',
        card_motion(motion),
        '<style>text{font-variant-numeric:tabular-nums}.value{font-weight:650;text-anchor:end}'
        '@media(max-width:360px){.row text{font-size:16.5px;letter-spacing:-.25px}'
        '.row .value{font-size:17px}.caption{font-size:15px}}</style>',
        '<defs><radialGradient id="wash" cx="0" cy="0" r=".88">'
        f'<stop stop-color="{accent}" stop-opacity="{t["tint"]}"/><stop offset="1" stop-color="{accent}" stop-opacity="0"/>'
        '</radialGradient></defs>',
        f'<rect x=".5" y=".5" width="401" height="251" rx="18" stroke="{t["stroke"]}" fill="{t["bg"]}"/>',
        '<rect x="1" y="1" width="400" height="250" rx="17.5" fill="url(#wash)"/>',
        f'<path d="{icon}" transform="translate(21 19)" fill="none" stroke="{accent}" stroke-width="2" '
        'stroke-linejoin="round" stroke-linecap="round"/>',
        f'<text x="54" y="38" font-size="20" fill="{t["title"]}" font-weight="650" letter-spacing="-.5">{heading}</text>',
        f'<path d="M21 58.5H381" stroke="{t["line"]}"/>',
    ]


def activity_svg(theme):
    t = CARD_THEMES[theme]
    lines = card_header(
        t, esc(activity_title()), 'Contributions', 'M1 12h5l4-10 4 20 4-10h5', t['gold'],
        '@keyframes draw { from { stroke-dasharray:0 365; opacity:0 } 8% { opacity:1 } }\n'
        '.ring { animation:draw 1.35s cubic-bezier(.3,0,.15,1) .1s backwards }')
    lines.append(f'<path d="M266.5 79V230" stroke="{t["line"]}"/>')
    for i, (icon, label, value) in enumerate(ACTIVITY_ROWS):
        cy = 86 + 34 * i
        lines.append(f'<g class="row" style="animation-delay:{100 + 130 * i}ms">')
        lines.append(
            f'<path d="{icon}" transform="translate(21 {cy - 8}) scale(.8)" fill="none" '
            f'stroke="{t["gold"]}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/>')
        lines.append(
            f'<text x="47" y="{cy + 5.5}" font-size="15.5" fill="{t["label"]}" '
            f'font-weight="450" letter-spacing="-.15">{esc(label)}</text>')
        lines.append(
            f'<text class="value" x="245" y="{cy + 5.5}" font-size="17" fill="{t["title"]}">{value()}</text>')
        lines.append('</g>')
    lines += [
        f'<defs><linearGradient id="ember" x1="0" y1="1" x2="0" y2="0"><stop stop-color="{t["end"]}"/><stop offset="1" stop-color="{t["start"]}"/></linearGradient></defs>',
        '<g transform="translate(334 127)">',
        f'<circle r="48" stroke="{t["sub"]}" stroke-opacity=".48" stroke-width="3" pathLength="60" stroke-dasharray=".25 1.75" fill="none"/>',
        f'<circle r="40" stroke="{t["track"]}" stroke-width="5" fill="none"/>',
        f'<circle class="ring" r="40" stroke="url(#ember)" stroke-width="5" stroke-linecap="round" fill="none" transform="rotate(-90)" pathLength="365" stroke-dasharray="{active_days} 365"/>',
        f'<path d="{GITHUB_MARK}" transform="translate(-21 -21) scale(1.75)" fill="{t["title"]}"/>',
        '</g>',
        f'<text x="334" y="204" text-anchor="middle" font-size="21" fill="{t["title"]}" font-weight="650">{active_days}'
        f'<tspan fill="{t["sub"]}" font-size="15" font-weight="450"> / 365</tspan></text>',
        f'<text class="caption" x="334" y="225" text-anchor="middle" font-size="14.5" fill="{t["sub"]}">active days</text>',
        '',
        '</svg>',
    ]
    return '\n'.join(lines)


# ---------------------------------------------------------------- languages card
LANG_COLORS = {
    'Python': '#4a9ee6', 'JavaScript': '#f1d65b', 'HTML': '#ed7351',
    'CSS': '#ac8df3', 'Shell': '#79cf80', 'TypeScript': '#3178c6',
    'Go': '#00add8', 'Rust': '#dea584', 'Java': '#b07219', 'C': '#8b949e',
    'C++': '#8b949e', 'Ruby': '#701516', 'PHP': '#4f5d95', 'Swift': '#f05138',
    'Kotlin': '#a97bff', 'Dart': '#00b4ab', 'Vue': '#41b883', 'SCSS': '#c6538c',
}
LANG_FALLBACK = ['#8b949e', '#6e40c9', '#28a745', '#d29922', '#0969da', '#bf8700', '#1f883d', '#8250df']


def lang_color(name):
    if name in LANG_COLORS:
        return LANG_COLORS[name]
    return LANG_FALLBACK[sum(name.encode('utf-8')) % len(LANG_FALLBACK)]


def pct_str(size):
    pct = size * 100 / lang_total
    return '<0.01%' if pct < 0.005 else f'{pct:.2f}%'


def languages_title_text():
    return ', '.join(f'{esc(name)} {esc(pct_str(size))}' for name, size in langs)


def languages_svg(theme):
    t = CARD_THEMES[theme]
    title = f'Top Languages by code size. {languages_title_text()}.'
    lines = card_header(
        t, title, 'Languages by size', 'M6 6l-5 6 5 6M18 6l5 6-5 6M15 3 9 21', t['blue'],
        '@keyframes grow { from { width:0 } }\n'
        '#bar rect { animation:grow 1.35s cubic-bezier(.3,0,.15,1) .1s backwards }')
    lines += [
        f'<rect x="255" y="17" width="126" height="28" rx="14" fill="{t["blue"]}" fill-opacity=".09"/>',
        f'<text class="caption" x="318" y="36" text-anchor="middle" font-size="13.5" fill="{t["blue"]}" font-weight="500">{len(repos)} owned repos</text>',
        '<clipPath id="bar"><rect x="20" y="81" width="362" height="11" rx="5.5"/></clipPath>',
        f'<rect x="20" y="81" width="362" height="11" rx="5.5" fill="{t["track"]}"/>',
        f'<path d="M201 116V228M21 152.5H187M215 152.5H381M21 198.5H187M215 198.5H381" stroke="{t["line"]}"/>',
    ]
    cumulative = 0
    for i, (name, size) in enumerate(langs):
        share = size / lang_total
        x = 20 + 362 * cumulative
        width = 362 * share
        cumulative += share
        color = lang_color(name)
        col = 0 if i < 3 else 1
        row = i % 3
        cy = 129 + 46 * row
        ty = cy + 5.5
        if col == 0:
            cx, nx, px = 26, 40, 186
        else:
            cx, nx, px = 220, 234, 381
        lines.append(f'<rect x="{x:.6f}" y="81" width="{width:.6f}" height="11" fill="{color}" clip-path="url(#bar)"/>')
        lines.append(f'<g class="row" style="animation-delay:{230 + 170 * row}ms">')
        lines.append(f'<circle cx="{cx}" cy="{cy}" r="5" fill="{color}"/>')
        lines.append(f'<text x="{nx}" y="{ty}" font-size="15.5" fill="{t["label"]}" font-weight="450" letter-spacing="-.15">{esc(name)}</text>')
        lines.append(f'<text class="value" x="{px}" y="{ty}" font-size="15.5" fill="{t["title"]}">{esc(pct_str(size))}</text>')
        lines.append('</g>')
    lines += ['', '</svg>']
    return '\n'.join(lines)


# ---------------------------------------------------------------- profile calendar
SNAKE_THEMES = {
    'dark': {'title': '#f0f6fc', 'label': '#9198a1', 'border': '#3d444d',
             'palette': ['#151b23', '#033a16', '#196c2e', '#2ea043', '#56d364']},
    'light': {'title': '#1f2328', 'label': '#59636e', 'border': '#d1d9e0',
              'palette': ['#eff2f5', '#aceebb', '#4ac26b', '#2da44e', '#116329']},
}
SEGMENT_FILLS = ['#e86223', '#e86223', '#ff832d', '#ff832d', '#ffad3b',
                 '#ffad3b', '#ffcb61', '#ffcb61', '#ffed9a', '#ffed9a', '#fff8cd']
PITCH = 13
GRID_X, GRID_Y = 45, 35
CELL = 10
MIDDLE_ROW = 3
APPROACH_STEP = .105
ACTIVE_STEP = APPROACH_STEP * 1.5
GOLD_HOLD = 2.5
GOLD_FADE = 1.5


def snake_pass(rng, first_active, days):
    last_col, last_row = divmod(len(days) - 1, 7)
    # Before Wednesday the center of the final column is outside the dated grid.
    if last_row < MIDDLE_ROW:
        last_col -= 1
    path = [(x, MIDDLE_ROW) for x in range(min(first_active, last_col) + 1)]
    col, row = path[-1]
    while col < last_col:
        if col + 1 == last_col:
            target = MIDDLE_ROW
        elif col == first_active and not days[col * 7 + row][2]:
            target = rng.choice([r for r in range(7) if days[col * 7 + r][2]])
        elif col + 2 < last_col and rng.random() < .28:
            # Two-column hairpins let the snake turn left without retracing its body.
            step = rng.choice([d for d in (-1, 1) if 0 <= row + 2 * d < 7])
            path.extend([(col+1, row), (col+1, row+step), (col, row+step),
                         (col, row+2*step), (col+1, row+2*step), (col+2, row+2*step)])
            col, row = path[-1]
            continue
        else:
            rows = range(max(0, row-2), min(7, row+3))
            target = rng.choices(rows, weights=[1 + days[(col+1)*7 + r][2] for r in rows])[0]
        while row != target:
            row += 1 if row < target else -1
            path.append((col, row))
        col += 1
        path.append((col, row))
    return path


def snake_motion(days):
    rng = random.Random(days[-1][0].isoformat())
    columns = (len(days) + 6) // 7
    first_active = next((i // 7 for i, day in enumerate(days) if day[2]), columns)
    timeline = []
    hits = []
    elapsed = 0
    for _ in range(3):
        route = snake_pass(rng, first_active, days)
        previous = -2
        timeline.append((elapsed, previous, MIDDLE_ROW))
        for col, row in route:
            # Change pace on departure from the first active column, including vertical turns.
            step = APPROACH_STEP if previous < first_active else ACTIVE_STEP
            elapsed += step * (2 if previous == -2 else 1)
            timeline.append((elapsed, col, row))
            if days[col * 7 + row][2]:
                hits.append((col, row, elapsed))
            previous = col
        # Let the tail clear the right edge before the next pass enters on the left.
        exit_col = columns + 4
        elapsed += (exit_col - previous) * (ACTIVE_STEP if previous >= first_active else APPROACH_STEP)
        timeline.append((elapsed, exit_col, MIDDLE_ROW))

    travel = ['@keyframes travel{']
    for at, col, row in timeline:
        x, y = GRID_X + PITCH * col + CELL/2, GRID_Y + PITCH * row + CELL/2
        pct = at * 100 / elapsed + (.00001 if at and col < 0 else 0)
        timing = ';animation-timing-function:step-end' if col >= columns else ''
        travel.append(f'{pct:.6f}%{{transform:translate({x:g}px,{y:g}px){timing}}}')
    travel.append('}')
    return ''.join(travel), elapsed, hits


snake_css, duration, gold_hits = snake_motion(cal_days)


def snake_svg(theme):
    t = SNAKE_THEMES[theme]
    current = (ASSETS / f'snake-{theme}.svg').read_text(encoding='utf-8')
    css_start = current.index('@keyframes as-flow{')
    css_end = current.index('\n</style>', css_start)
    ember_css = current[css_start:css_end].strip()
    sig_start = current.index('<g id="as-signature"')
    signature = current[sig_start:current.index('</svg>', sig_start)].rstrip()
    for marker in ('as-front', 'as-back', 'as-beam', 'as-star',
                   'id="thread"', 'id="mark-ember"', 'id="wave"'):
        if marker not in signature:
            raise RuntimeError(f'Ember Pulse signature marker {marker} missing in snake-{theme}.svg')

    signature = re.sub(r'<g id="as-signature"[^>]*>',
                       '<g id="as-signature" aria-hidden="true" transform="translate(0 -181) scale(.91)">',
                       signature, count=1)
    title = (f'{num(total_contributions)} contributions from {month_day_year(cal_start)} '
             f'to {month_day_year(cal_end)}. Each column starts on Sunday.')
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="746" height="228" viewBox="0 0 746 228" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Arial,sans-serif" font-size="12" role="img" aria-labelledby="title">',
        f'<title id="title">{esc(title)}</title>',
        '<defs>',
        '<clipPath id="grid"><rect x="43" y="33" width="692" height="92"/></clipPath>',
        '<linearGradient id="gold" x2=".25" y2="1"><stop stop-color="#ffe58b"/><stop offset="1" stop-color="#ffa622"/></linearGradient>',
        f'<rect id="trail-cell" width="{CELL}" height="{CELL}" rx="2" fill="url(#gold)"/>',
        '<radialGradient id="glow"><stop stop-color="#ff9d18" stop-opacity=".93"/><stop offset="1" stop-color="#ff6114" stop-opacity="0"/></radialGradient>',
        '</defs>',
        '<style>',
        '@media(max-width:600px){text{font-size:16px}.weekday{font-size:14px}.extra{display:none}}',
        '@media(max-width:430px){text{font-size:24px}.weekday,.alternate{display:none}.end{transform:translateX(-16px)}.legend{transform:translate(-421px -90px) scale(1.65)}.legend text{font-size:14px}}',
        f'.segment{{animation:travel {duration:.4f}s linear infinite}}',
        snake_css,
        f'.trail{{opacity:0;animation:gild {duration:.4f}s ease-in-out infinite}}',
        f'@keyframes gild{{0%,{100 * GOLD_HOLD / duration:.6f}%{{opacity:1}}'
        f'{100 * (GOLD_HOLD + GOLD_FADE) / duration:.6f}%,100%{{opacity:0}}}}',
        '.flare{animation:beat 1.8s ease-in-out infinite alternate}',
        '@keyframes beat{from{opacity:.65;transform:scale(.82)}to{opacity:1;transform:scale(1.14)}}',
        '@media(prefers-reduced-motion:reduce){*{animation:none!important}}',
        '@media(prefers-reduced-motion:reduce){.segment{display:none}}',
        ember_css,
        '</style>',
        f'<rect x=".5" y=".5" width="745" height="160" rx="6" stroke="{t["border"]}" fill="none"/>',
        f'<g fill="{t["title"]}">',
    ]
    months = [(i, day) for i, (day, _, _) in enumerate(cal_days[::7]) if i == 0 or day.day <= 7]
    for n, (col, day) in enumerate(months):
        if col == 0 and months[1][0] == 1:
            continue
        kind = 'alternate' if n % 2 else 'month'
        if col == 0 and months[1][0] == 2:
            kind = 'extra'
        if col >= 51:
            kind += ' end'
        lines.append(f'<text class="{kind}" x="{min(GRID_X + col * PITCH, 708)}" y="29">{abbr(day)}</text>')
    for row, name in [(1, 'Mon'), (3, 'Wed'), (5, 'Fri')]:
        lines.append(f'<text class="weekday" x="13" y="{GRID_Y + row * PITCH + 9}">{name}</text>')
    lines.append('</g>')
    for i, (day, count, level) in enumerate(cal_days):
        col, row = divmod(i, 7)
        lines.append(
            f'<rect data-date="{day}" data-count="{count}" x="{GRID_X + col * PITCH}" '
            f'y="{GRID_Y + row * PITCH}" width="{CELL}" height="{CELL}" rx="2" fill="{t["palette"][level]}"/>')
    lines.append('<g clip-path="url(#grid)">')
    # Separate visits can span the loop boundary. Fading the overlay reveals the exact daily level.
    for col, row, arrival in gold_hits:
        lines.append(f'<use class="trail" xlink:href="#trail-cell" x="{GRID_X + col * PITCH}" '
                     f'y="{GRID_Y + row * PITCH}" style="animation-delay:{arrival:.4f}s"/>')
    for i, fill in enumerate(SEGMENT_FILLS):
        delay = APPROACH_STEP * (len(SEGMENT_FILLS) - i) / 2
        radius = 2 + .29 * i
        lines.append(
            f'<g class="segment" style="animation-delay:{delay:.5f}s">'
            f'<circle r="{radius:.2f}" fill="{fill}"/></g>')
    lines.append(
        '<g class="segment"><g transform="scale(.46)">'
        '<circle class="flare" r="30" fill="url(#glow)"/>'
        '<circle r="13" fill="#fff8cd"/>'
        '<path d="M-12 0Q-1-1 0-12Q1-1 12 0Q1 1 0 12Q-1 1-12 0" fill="#f57a18"/>'
        '<circle r="2.6" fill="white"/></g></g></g>')
    lines.append(f'<g fill="{t["label"]}"><text x="40" y="144">{abbr(cal_start)} {cal_start.day}, {cal_start.year} to '
                 f'{abbr(cal_end)} {cal_end.day}, {cal_end.year}</text>')
    lines.append('<g class="legend"><text x="603" y="144" text-anchor="end">Less</text>')
    for i, fill in enumerate(t['palette']):
        lines.append(f'<rect x="{607 + 14 * i}" y="134" width="10" height="10" rx="3" fill="{fill}"/>')
    lines.append('<text x="677" y="144">More</text></g></g>')
    lines.append(signature)
    lines.append('</svg>')
    return '\n'.join(lines)


# ---------------------------------------------------------------- README
def sub_once(pattern, replacement, text, label):
    new_text, count = re.subn(pattern, lambda _m: replacement, text)
    if count != 1:
        raise RuntimeError(f'README pattern for {label} matched {count} times (expected 1)')
    return new_text


def updated_readme():
    text = (ROOT / 'README.md').read_text(encoding='utf-8')
    activity_alt = f'alt="{esc(activity_title())}"'
    text = sub_once(r'alt="Total stars earned [^"]*"', activity_alt, text, 'activity alt')
    languages_alt = f'alt="Top Languages by code size. {languages_title_text()}."'
    text = sub_once(r'alt="Top Languages by code size\.[^"]*"', languages_alt, text, 'languages alt')
    heading = (f'<strong>{num(total_contributions)} contributions</strong> · '
               f'Longest&nbsp;streak&nbsp;of&nbsp;<strong>{best_streak}&nbsp;days</strong>')
    text = sub_once(r'<strong>[\d,]+ contributions</strong> · Longest&nbsp;streak&nbsp;of&nbsp;<strong>\d+&nbsp;days</strong>',
                    heading, text, 'contributions heading')
    snake_alt = (f'alt="GitHub contribution calendar with a golden snake, '
                 f'{month_day_year(cal_start)} to {month_day_year(cal_end)}."')
    text = sub_once(r'alt="GitHub contribution calendar [^"]*"', snake_alt, text, 'snake alt')
    return text


# ---------------------------------------------------------------- write
outputs = {
    'README.md': updated_readme(),
    'assets/activity-dark.svg': activity_svg('dark'),
    'assets/activity-light.svg': activity_svg('light'),
    'assets/languages-dark.svg': languages_svg('dark'),
    'assets/languages-light.svg': languages_svg('light'),
    'assets/snake-dark.svg': snake_svg('dark'),
    'assets/snake-light.svg': snake_svg('light'),
}
for rel, content in outputs.items():
    if rel.endswith('.svg'):
        ET.fromstring(content)
        if 'snake-' in rel:
            for marker in ('as-front', 'as-back', 'as-beam', 'as-star', '@keyframes as-flow'):
                if marker not in content:
                    raise RuntimeError(f'{marker} missing from regenerated {rel}')

changed = []
for rel, content in outputs.items():
    path = ROOT / rel
    if path.read_text(encoding='utf-8') != content:
        path.write_text(content, encoding='utf-8', newline='\n')
        changed.append(rel)

print(f'Window {stats_start}..{stats_end}: stars={stars} commits={commits} prs={prs} '
      f'issues={issues} contributed={contributed} total={total_contributions} '
      f'active={active_days} streak={best_streak} calendar={cal_start}..{cal_end}')
print('Changed files:', ', '.join(changed) if changed else 'none')
