#!/usr/bin/env python3
"""Regenerate the GitHub profile cards and weekly calendar from live GitHub data.

Runs daily via GitHub Actions (see .github/workflows/update-profile.yml).
Requires PROFILE_TOKEN: a token for the profile owner that can read all of
their repositories (including private ones). The default GITHUB_TOKEN cannot
see private repositories, so without this secret nothing is updated — by
design, to avoid silently publishing public-only numbers.

Methodology (matches the hand-built 2026-12-13 snapshot exactly):
  * Stars / languages: sum over owned, non-fork repositories.
  * Authored commits / PRs / issues: search API over the trailing 365 days.
  * Repos contributed to: owned repos with >= 1 authored commit in the
    window, plus the external count from GraphQL repositoriesContributedTo.
  * Total contributions / active days / streak: GraphQL contribution
    calendar filtered to the trailing 365 days (single source of truth).
  * Weekly calendar: last 26 Monday-Sunday weeks ending on the most recent
    Sunday, levels taken straight from the GraphQL contributionLevel.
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
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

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
LEVEL_INDEX = {'NONE': 0, 'FIRST_QUARTILE': 1, 'SECOND_QUARTILE': 2,
               'THIRD_QUARTILE': 3, 'FOURTH_QUARTILE': 4}
SNAKE_DURATION = 26.39
RUN_LENGTHS = (56, 57, 57)
# Two steps off each edge per pass keep the cadence and the glow outside the frame at wrap.
SNAKE_STEPS = sum(length + 4 for length in RUN_LENGTHS)
STEP = SNAKE_DURATION / SNAKE_STEPS


def esc(text):
    return (str(text).replace('&', '&amp;').replace('<', '&lt;')
            .replace('>', '&gt;').replace('"', '&quot;'))


def num(value):
    return f'{value:,}'


def month_day(d):
    return f'{MONTHS_FULL[d.month]} {d.day}'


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
cal_end = stats_end - timedelta(days=(stats_end.weekday() + 1) % 7)
cal_start = cal_end - timedelta(days=181)
assert cal_start.weekday() == 0 and cal_end.weekday() == 6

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

GRAPHQL = '''
query($login: String!, $from: DateTime!, $to: DateTime!) {
  user(login: $login) {
    repositoriesContributedTo { totalCount }
    contributionsCollection(from: $from, to: $to) {
      contributionCalendar {
        weeks { contributionDays { date contributionCount contributionLevel } }
      }
    }
  }
}'''
# Fetch the calendar in two overlapping chunks. A single query cannot be
# padded: GitHub caps the span at 1 year, and the calendar snaps to whole
# Sunday weeks, which can drop the exact boundary day (seen in the first
# Actions run: missing 2025-12-13). Chunk 1 starts a week early, chunk 2
# covers the tail with its own padding, and day_at() picks exact dates.
def fetch_calendar(frm, to):
    gql = graphql(GRAPHQL, {
        'login': LOGIN,
        'from': f'{frm.isoformat()}T00:00:00Z',
        'to': f'{to.isoformat()}T00:00:00Z',
    })['user']
    result = {}
    for week in gql['contributionsCollection']['contributionCalendar']['weeks']:
        for day in week['contributionDays']:
            if day['date'] in result:
                raise RuntimeError(f"Duplicate calendar day {day['date']}")
            result[day['date']] = day
    return gql['repositoriesContributedTo']['totalCount'], result


external_contributed, chunk1 = fetch_calendar(
    stats_start - timedelta(days=7), stats_start + timedelta(days=357))
_, chunk2 = fetch_calendar(
    stats_end - timedelta(days=30), stats_end + timedelta(days=7))
contributed = owned_active + external_contributed

days_by_date = {}
for chunk in (chunk1, chunk2):
    for key, day in chunk.items():
        if key in days_by_date and days_by_date[key] != day:
            raise RuntimeError(f'Conflicting calendar data for {key}')
        days_by_date[key] = day


def day_at(d):
    key = d.isoformat()
    if key not in days_by_date:
        raise RuntimeError(f'Missing calendar day {key}')
    return days_by_date[key]


stats_days = [day_at(stats_start + timedelta(days=i)) for i in range(365)]
total_contributions = sum(d['contributionCount'] for d in stats_days)
active_days = sum(1 for d in stats_days if d['contributionCount'] > 0)
streak = best_streak = 0
for d in stats_days:
    streak = streak + 1 if d['contributionCount'] > 0 else 0
    best_streak = max(best_streak, streak)

cal_days = [day_at(cal_start + timedelta(days=i)) for i in range(182)]
weeks = [sum(d['contributionCount'] for d in cal_days[i:i + 7]) for i in range(0, 182, 7)]
peak = max(weeks)
if peak <= 0:
    raise RuntimeError('Weekly peak is zero; refusing to regenerate an empty calendar.')
peak_idx = weeks.index(peak)
peak_start = cal_start + timedelta(days=7 * peak_idx)
peak_end = peak_start + timedelta(days=6)

# ---------------------------------------------------------------- activity card
ACTIVITY_THEMES = {
    'dark': {'bg': '#101d2c', 'stroke': '#30475d', 'title': '#f7f4ed',
             'label': '#cdd9e7', 'value': '#f7f4ed', 'icon': '#ffb35b',
             'grad2': '#ffb35b', 'mark': '#f7f4ed', 'sub': '#a6bbd2'},
    'light': {'bg': '#f8fbff', 'stroke': '#ccddec', 'title': '#112940',
              'label': '#2f465b', 'value': '#112940', 'icon': '#a04a06',
              'grad2': '#a04a06', 'mark': '#112940', 'sub': '#48617b'},
}
ACTIVITY_ROWS = [
    ('M10 1.8 12.53 7l5.77.83-4.17 4.06.99 5.75L10 14.93l-5.13 2.71.99-5.75-4.17-4.06L7.46 7Z',
     67, 'Total stars earned', lambda: num(stars)),
    ('M2 7V2.6M2 7h4.3M2.3 6.8A8 8 0 1 1 2.4 13M10 5.7v4.7l3.2 1.8',
     98, 'Authored commits (1y)', lambda: num(commits)),
    ('M4 6v8m-2 2a2 2 0 1 0 4 0 2 2 0 1 0-4 0M2 4a2 2 0 1 0 4 0 2 2 0 1 0-4 0M14 16a2 2 0 1 0 4 0 2 2 0 1 0-4 0M16 14V7a3 3 0 0 0-3-3h-3m2.5-2.5L10 4l2.5 2.5',
     129, 'Total PRs', lambda: num(prs)),
    ('M18 10a8 8 0 1 1-16 0 8 8 0 1 1 16 0M12 10a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
     160, 'Total issues', lambda: num(issues)),
    ('M3 15.7V4a2 2 0 0 1 2-2h11.5v12.3M3 15.7A1.7 1.7 0 0 1 4.7 17.4H6M3 15.7A1.7 1.7 0 0 1 4.7 14H16.5v3.5h-2.2M7 5.3v4M9 14v4.4l1.6-1.2 1.6 1.2V14',
     191, 'Repos contributed to (1y)', lambda: num(contributed)),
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


def activity_svg(theme):
    t = ACTIVITY_THEMES[theme]
    title = (f'Total stars earned {num(stars)}, Authored commits (1y) {num(commits)}, '
             f'Total PRs {num(prs)}, Total issues {num(issues)}, '
             f'Repos contributed to (1y) {num(contributed)}. '
             f'{active_days} active days in the year.')
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="410" height="240" viewBox="-4 -6 410 240" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Arial,sans-serif" role="img" aria-labelledby="title">',
        f'<title id="title">{esc(title)}</title>',
        f'<rect x=".5" y=".5" width="401" height="227" rx="16" stroke="{t["stroke"]}" fill="{t["bg"]}"/>',
        f'<text x="20" y="37" text-anchor="start" font-size="21" fill="{t["title"]}" font-weight="700" letter-spacing="-0.45" >GitHub Stats</text>',
        f'<path d="M20 53H382" stroke="{t["stroke"]}"/>',
    ]
    for icon, ty, label, value in ACTIVITY_ROWS:
        lines.append(
            f'<path d="{icon}" transform="translate(19 {ty}) scale(.88)" fill="none" '
            f'stroke="{t["icon"]}" stroke-width="1.75" stroke-linecap="round" stroke-linejoin="round"/>')
        lines.append(
            f'<text x="44" y="{ty + 15}" text-anchor="start" font-size="15.8" fill="{t["label"]}" '
            f'font-weight="550" letter-spacing="-0.24" >{esc(label)}</text>')
        lines.append(
            f'<text x="264" y="{ty + 15}" text-anchor="end" font-size="17.5" fill="{t["value"]}" '
            f'font-weight="700" letter-spacing="-0.2" >{value()}</text>')
    lines += [
        f'<defs><linearGradient id="ember" x1="0" y1="1" x2=".9" y2=".1"><stop stop-color="#ee7328"/><stop offset="1" stop-color="{t["grad2"]}"/></linearGradient></defs>',
        f'<circle cx="333" cy="117" r="42" stroke="{t["stroke"]}" stroke-width="6" fill="none"/>',
        f'<circle cx="333" cy="117" r="42" stroke="url(#ember)" stroke-width="6" stroke-linecap="round" fill="none" transform="rotate(-90 333 117)" pathLength="365" stroke-dasharray="{active_days} 365"/>',
        f'<path d="{GITHUB_MARK}" transform="translate(305 89) scale(2.33333)" fill="{t["mark"]}"/>',
        f'<text x="333" y="187" text-anchor="middle" font-size="16.5" fill="{t["value"]}" font-weight="650" letter-spacing="-0.2" >{active_days} / 365</text>',
        f'<text x="333" y="206" text-anchor="middle" font-size="15" fill="{t["sub"]}" font-weight="500" letter-spacing="0" >active days</text>',
        '',
        '</svg>',
    ]
    return '\n'.join(lines)


# ---------------------------------------------------------------- languages card
LANG_THEMES = {
    'dark': {'bg': '#101d2c', 'stroke': '#30475d', 'title': '#f7f4ed',
             'sub': '#a6bbd2', 'name': '#cdd9e7', 'pct': '#f7f4ed'},
    'light': {'bg': '#f8fbff', 'stroke': '#ccddec', 'title': '#112940',
              'sub': '#48617b', 'name': '#2f465b', 'pct': '#112940'},
}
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
    t = LANG_THEMES[theme]
    title = f'Top Languages by code size. {languages_title_text()}.'
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="410" height="240" viewBox="-4 -6 410 240" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Arial,sans-serif" role="img" aria-labelledby="title">',
        f'<title id="title">{title}</title>',
        f'<rect x=".5" y=".5" width="401" height="227" rx="16" stroke="{t["stroke"]}" fill="{t["bg"]}"/>',
        f'<text x="20" y="37" text-anchor="start" font-size="21" fill="{t["title"]}" font-weight="700" letter-spacing="-0.45" >Top Languages</text>',
        f'<text x="382" y="36" text-anchor="end" font-size="15.2" fill="{t["sub"]}" font-weight="500" letter-spacing="0" >{len(repos)} owned repos</text>',
        f'<path d="M20 53H382" stroke="{t["stroke"]}"/><clipPath id="bar"><rect x="20" y="73" width="362" height="14" rx="7"/></clipPath>',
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
        cy = 116.5 + 36 * row
        ty = 122 + 36 * row
        if col == 0:
            cx, nx, px = 26, 39, 189
        else:
            cx, nx, px = 219, 232, 382
        lines.append(f'<rect x="{x:.6f}" y="73" width="{width:.6f}" height="14" fill="{color}" clip-path="url(#bar)"/>')
        lines.append(f'<circle cx="{cx}" cy="{cy}" r="5.6" fill="{color}"/>')
        lines.append(f'<text x="{nx}" y="{ty}" text-anchor="start" font-size="16.4" fill="{t["name"]}" font-weight="500" letter-spacing="-0.22" >{esc(name)}</text>')
        lines.append(f'<text x="{px}" y="{ty}" text-anchor="end" font-size="16.4" fill="{t["pct"]}" font-weight="650" letter-spacing="-0.25" >{esc(pct_str(size))}</text>')
    lines += ['', '</svg>']
    return '\n'.join(lines)


# ---------------------------------------------------------------- weekly snake
SNAKE_THEMES = {
    'dark': {'tide': '#ffb35b', 'title': '#f7f4ed', 'peak': '#ffb35b',
             'label': '#a6bbd2',
             'palette': ['#1e3144', '#86402a', '#bf5f2e', '#ee8b39', '#ffd58c']},
    'light': {'tide': '#a04a06', 'title': '#112940', 'peak': '#a04a06',
              'label': '#48617b',
              'palette': ['#e5ecf3', '#ffdbad', '#ffb267', '#e2752c', '#a43812']},
}
SEGMENT_FILLS = ['#e86223', '#e86223', '#ff832d', '#ff832d', '#ffad3b',
                 '#ffad3b', '#ffcb61', '#ffcb61', '#ffed9a', '#ffed9a', '#fff8cd']
SNAKE_PHASE = 9  # Start with the entire tail already in view.


def snake_pass(rng, length, levels, seen, starts):
    # Short detours are allowed, but reserve enough steps to reach the right edge.
    directions = (('R', 1, 0, 2.35), ('L', -1, 0, 1.4), ('U', 0, -1, 1.3), ('D', 0, 1, 1.3))
    candidates = []
    for _ in range(7000):
        path = [(0, rng.randint(1, 5))]
        moves = 'R'
        furthest = 0
        while len(path) < length:
            col, row = path[-1]
            remaining = length - len(path) - 1
            options, weights = [], []
            for direction, dx, dy, weight in directions:
                cell = x, y = col + dx, row + dy
                if not (max(0, furthest - 3) <= x < 26 and 0 <= y < 7) or cell in path:
                    continue
                if remaining < 25 - x or (x == 25 and remaining) or moves.endswith(direction * 4):
                    continue
                weight *= 1.12 if moves[-1] == direction else 1
                weight *= 1 + 0.095 * levels.get(cell, 0)
                options.append((cell, direction))
                weights.append(weight / (1 + 0.48 * seen[cell]))
            if not options:
                break
            cell, direction = rng.choices(options, weights)[0]
            path.append(cell)
            moves += direction
            furthest = max(furthest, cell[0])

        if len(path) != length or path[0] in starts or len({y for x, y in path}) < 6:
            continue
        if not (4 <= moves.count('L') <= 8 and 'L' in moves[:17] and 'L' in moves[30:]):
            continue
        if min(moves.count('U'), moves.count('D')) < 6:
            continue

        # Prefer fresh pickups and distribute turns along the whole crossing.
        score = sum((1 + 0.14 * levels[c]) / (1 + seen[c]) for c in path if c in levels)
        score -= sum(abs(x - 25 * i / (length - 1)) for i, (x, y) in enumerate(path)) * 0.085
        turns = sum(a != b for a, b in zip(moves, moves[1:]))
        score -= abs(turns - 27) * 0.4
        score += sum(len({y for x, y in path if a <= x <= a + 7}) for a in (0, 9, 18)) * 0.7
        score += sum(len(set(moves[i:i + 14])) for i in range(0, length - 13, 7)) * 0.8
        candidates.append((score, moves, path))
        if len(candidates) == 30:
            break
    if not candidates:
        raise RuntimeError('Could not generate a valid snake crossing.')
    return max(candidates)[2]


def snake_motion(levels, day):
    # GitHub renders the SVG as an image. Precompute the paths once for both
    # themes and use a date seed so rerunning the updater produces the same file.
    rng = random.Random(day.isoformat())
    starts, seen = set(), Counter()
    visits = defaultdict(list)
    travel = ['@keyframes travel{']
    tick = 0
    for length in RUN_LENGTHS:
        route = snake_pass(rng, length, levels, seen, starts)
        starts.add(route[0])
        seen.update(route)
        # The discontinuity is entirely outside the viewBox. A stepped interval
        # prevents interpolation across the chart, including for the tail.
        entry = tick + (0.00001 if tick else 0)
        travel.append(f'{entry * 100 / SNAKE_STEPS:.7f}%{{transform:translate(-40px,{134 + 30 * route[0][1]}px)}}')
        for i, cell in enumerate(route):
            x, y = cell
            arrival = tick + 2.5 + i
            travel.append(f'{arrival * 100 / SNAKE_STEPS:.7f}%{{transform:translate({35 + 30 * x}px,{134 + 30 * y}px)}}')
            if cell in levels:
                visits[cell].append(arrival)
        tick += length + 4
        travel.append(f'{tick * 100 / SNAKE_STEPS:.7f}%{{transform:translate(860px,{134 + 30 * route[-1][1]}px);animation-timing-function:step-end}}')
    travel.append('}')

    # Cells can share a fade pattern, but each has its own first arrival time.
    patterns, styles = {}, {}
    for cell in levels:
        times = visits.get(cell)
        if not times:
            continue
        pattern = tuple(t - times[0] for t in times)
        if pattern not in patterns:
            name = patterns[pattern] = f'eat{len(patterns)}'
            fades = []
            for offset in pattern:
                pct = offset * 100 / SNAKE_STEPS
                fades.append(f'{pct:.5f}%{{opacity:1}}{pct + .18:.5f}%,{pct + 5.8:.5f}%{{opacity:.12}}{pct + 9:.5f}%{{opacity:1}}')
            travel.append(f'@keyframes {name}{{' + ''.join(fades) + '100%{opacity:1}}')
        delay = (times[0] - SNAKE_STEPS - SNAKE_PHASE) * STEP
        styles[cell] = f' style="animation:{patterns[pattern]} {SNAKE_DURATION}s linear {delay:.5f}s infinite"'
    return travel, styles


day_levels = {divmod(i, 7): LEVEL_INDEX[day['contributionLevel']]
              for i, day in enumerate(cal_days) if day['contributionLevel'] != 'NONE'}
snake_css, day_styles = snake_motion(day_levels, stats_end)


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

    points = [(35 + 30 * i, 76 - 37 * v / peak) for i, v in enumerate(weeks)]
    path_points = ' '.join(f'L{x} {y:.3f}' for x, y in points)
    path_points = 'M' + path_points[1:]
    peak_x, peak_y = points[peak_idx]

    title = (f'Weekly contributions and a calendar, {month_day(cal_start)} '
             f'to {month_day_year(cal_end)}. Each column starts on Monday.')
    lines = [
        '<svg xmlns="http://www.w3.org/2000/svg" xmlns:xlink="http://www.w3.org/1999/xlink" width="820" height="464" viewBox="0 0 820 464" font-family="-apple-system,BlinkMacSystemFont,Segoe UI,Arial,sans-serif" role="img" aria-labelledby="title">',
        f'<title id="title">{esc(title)}</title>',
        '<defs>',
        f'<linearGradient id="tide" x1="0" y1="0" x2="0" y2="1"><stop stop-color="{t["tide"]}" stop-opacity=".38"/><stop offset="1" stop-color="{t["tide"]}" stop-opacity="0"/></linearGradient>',
        '<radialGradient id="glow"><stop stop-color="#ff9d18" stop-opacity=".93"/><stop offset="1" stop-color="#ff6114" stop-opacity="0"/></radialGradient>',
        '</defs>',
        '<style>',
        f'.segment{{animation:travel {SNAKE_DURATION}s linear infinite}}',
        *snake_css,
        '.flare{animation:beat 1.8s ease-in-out infinite alternate}',
        '@keyframes beat{from{opacity:.65;transform:scale(.82)}to{opacity:1;transform:scale(1.14)}}',
        '@media(prefers-reduced-motion:reduce){*{animation:none!important}}',
        '@media(prefers-reduced-motion:reduce){.segment{display:none}}',
        ember_css,
        '</style>',
        f'<text x="22" y="29" text-anchor="start" font-size="21" fill="{t["title"]}" font-weight="650" letter-spacing="-0.45" >Weekly contributions</text>',
        f'<text x="799" y="29" text-anchor="end" font-size="20" fill="{t["peak"]}" font-weight="600" letter-spacing="0" >Peak {num(peak)}</text>',
        f'<path d="{path_points}V79H35Z" fill="url(#tide)"/>'
        f'<path d="{path_points}" fill="none" stroke="{t["tide"]}" stroke-width="2.6" stroke-linejoin="round" stroke-linecap="round"/>'
        f'<circle cx="{peak_x}" cy="{peak_y:.1f}" r="10" fill="{t["tide"]}" opacity=".18"/>'
        f'<circle cx="{peak_x}" cy="{peak_y:.1f}" r="4.2" fill="{t["tide"]}"/>',
    ]
    prev_month = None
    for i in range(26):
        monday = cal_start + timedelta(days=7 * i)
        if i == 0 or monday.month != prev_month:
            lines.append(
                f'<text x="{35 + 30 * i}" y="107" text-anchor="middle" font-size="21" '
                f'fill="{t["label"]}" font-weight="500" letter-spacing="0" >{abbr(monday)}</text>')
        prev_month = monday.month
    for col in range(26):
        for row in range(7):
            lines.append(
                f'<rect x="{23 + 30 * col}" y="{122 + 30 * row}" width="24" height="24" '
                f'rx="5" fill="{t["palette"][0]}"/>')
    for (col, row), level in day_levels.items():
        style = day_styles.get((col, row), '')
        lines.append(
            f'<rect class="day" x="{23 + 30 * col}" y="{122 + 30 * row}" width="24" height="24" '
            f'rx="5" fill="{t["palette"][level]}"{style}/>')
    for i, fill in enumerate(SEGMENT_FILLS):
        delay = -SNAKE_DURATION - SNAKE_PHASE * STEP + (len(SEGMENT_FILLS) - i) * STEP / 2
        radius = 4.86 + 0.74 * i
        lines.append(
            f'<g class="segment" style="animation-delay:{delay:.5f}s">'
            f'<circle r="{radius:.2f}" fill="{fill}"/></g>')
    lines.append(
        f'<g class="segment" style="animation-delay:{-SNAKE_DURATION - SNAKE_PHASE * STEP:.5f}s">'
        '<circle class="flare" r="34" fill="url(#glow)"/>'
        '<circle r="13.00" fill="#fff8cd"/>'
        '<path d="M-12 0Q-1-1 0-12Q1-1 12 0Q1 1 0 12Q-1 1-12 0" fill="#f57a18"/>'
        '<circle r="2.6" fill="white"/></g>')
    lines.append(
        f'<text x="23" y="364" text-anchor="start" font-size="20" fill="{t["label"]}" '
        f'font-weight="400" letter-spacing="0" >Less</text>')
    for i, fill in enumerate(t['palette']):
        lines.append(
            f'<rect x="{76 + 24 * i}" y="348" width="18" height="18" rx="4" fill="{fill}"/>')
    lines.append(
        f'<text x="203" y="364" text-anchor="start" font-size="20" fill="{t["label"]}" '
        f'font-weight="400" letter-spacing="0" >More</text>')
    lines.append(
        f'<text x="798" y="364" text-anchor="end" font-size="20" fill="{t["label"]}" '
        f'font-weight="400" letter-spacing="0" >26 weeks</text>')
    lines.append('')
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
    activity_alt = (f'alt="Total stars earned {num(stars)}, Authored commits (1y) {num(commits)}, '
                    f'Total PRs {num(prs)}, Total issues {num(issues)}, '
                    f'Repos contributed to (1y) {num(contributed)}. '
                    f'{active_days} active days in the year."')
    text = sub_once(r'alt="Total stars earned [^"]*"', activity_alt, text, 'activity alt')
    languages_alt = f'alt="Top Languages by code size. {languages_title_text()}."'
    text = sub_once(r'alt="Top Languages by code size\.[^"]*"', languages_alt, text, 'languages alt')
    heading = (f'<strong>{num(total_contributions)} contributions</strong> · '
               f'Longest streak of <strong>{best_streak} days</strong>')
    text = sub_once(r'<strong>[\d,]+ contributions</strong> · Longest streak of <strong>\d+ days</strong>',
                    heading, text, 'contributions heading')
    sub_line = (f'<sub>{abbr(stats_start)} {stats_start.day}, {stats_start.year} '
                f'to {abbr(stats_end)} {stats_end.day}, {stats_end.year}</sub>')
    text = sub_once(r'<sub>[A-Za-z]+ \d+, \d+ to [A-Za-z]+ \d+, \d+</sub>',
                    sub_line, text, 'date range')
    if peak_start.month == peak_end.month:
        peak_range = f'{abbr(peak_start)} {peak_start.day} to {peak_end.day}'
    else:
        peak_range = f'{abbr(peak_start)} {peak_start.day} to {abbr(peak_end)} {peak_end.day}'
    snake_alt = (f'alt="Weekly contributions peaked at {num(peak)} on {peak_range}. '
                 f'A glowing snake follows 26 weeks of activity from '
                 f'{month_day(cal_start)} to {month_day_year(cal_end)}."')
    text = sub_once(r'alt="Weekly contributions peaked at [^"]*"', snake_alt, text, 'snake alt')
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
      f'active={active_days} streak={best_streak} peak={peak}')
print('Changed files:', ', '.join(changed) if changed else 'none')
