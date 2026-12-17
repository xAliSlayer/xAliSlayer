"""Read the same public calendar that visitors see on the profile."""

import re
import time
import urllib.request
from datetime import date
from html.parser import HTMLParser


class ProfileCalendar(HTMLParser):
    def __init__(self):
        super().__init__()
        self.cells = {}
        self.counts = {}
        self.total = None
        self.capture = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == 'td' and 'data-date' in a:
            day = date.fromisoformat(a['data-date'])
            if day in self.cells:
                raise ValueError('Duplicate calendar date')
            self.cells[day] = (a['id'], int(a['data-level']))
        elif ((tag == 'tool-tip' and a.get('for', '').startswith('contribution-day-')) or
              (tag == 'h2' and a.get('id') == 'js-contribution-activity-description')):
            self.capture = (tag, a.get('for'))
            self.text = ''

    def handle_data(self, data):
        if self.capture:
            self.text += data

    def handle_endtag(self, tag):
        if not self.capture or self.capture[0] != tag:
            return
        _, target = self.capture
        self.capture = None
        match = re.match(r'\s*(No|[\d,]+)\s+contributions?\b', self.text)
        if not match:
            raise ValueError('Unrecognized contribution count')
        count = 0 if match[1] == 'No' else int(match[1].replace(',', ''))
        if tag == 'h2':
            self.total = count
        elif target in self.counts:
            raise ValueError('Duplicate calendar tooltip')
        else:
            self.counts[target] = count

    def validated_days(self, today):
        # GitHub includes the whole first week and only elapsed days of the last.
        dates = sorted(self.cells)
        if (not 365 <= len(dates) <= 371 or dates[0].weekday() != 6 or
                dates[-1] != today or (dates[-1] - dates[0]).days != len(dates) - 1):
            raise ValueError('Incomplete or stale public calendar')
        days = []
        for index, day in enumerate(dates):
            key, level = self.cells[day]
            col, row = divmod(index, 7)
            if key != f'contribution-day-component-{row}-{col}':
                raise ValueError('Unexpected calendar coordinates')
            count = self.counts[key]
            if level not in range(5) or bool(level) != bool(count):
                raise ValueError('Invalid contribution level')
            days.append((day, count, level))
        if not self.total or sum(count for _, count, _ in days) != self.total:
            raise ValueError('Calendar sum differs from public profile')
        return days


def fetch_calendar(login, today):
    # Public HTML and authenticated GraphQL can assign events to different days.
    request = urllib.request.Request(f'https://github.com/users/{login}/contributions',
                                     headers={'Accept-Language': 'en', 'User-Agent': 'profile-updater'})
    for delay in (0, 2, 4):
        if delay:
            time.sleep(delay)
        try:
            with urllib.request.urlopen(request, timeout=30) as response:
                calendar = ProfileCalendar()
                calendar.feed(response.read().decode('utf-8'))
                calendar.close()
                return calendar.validated_days(today)
        except (OSError, ValueError, KeyError) as error:
            if delay == 4:
                raise RuntimeError('Cannot verify the public GitHub calendar. Keeping published stats.') from error
