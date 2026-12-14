"""Static statutory exchange calendar fallback bundled with the package."""
from datetime import date, timedelta
from pathlib import Path
from .common import DataError, read_json


def exchange_calendar(day, file=None):
    target = date.fromisoformat(day)
    path = Path(file) if file else Path(__file__).resolve().parent / 'resources' / ('calendar-%d.json' % target.year)
    record = read_json(path)
    if not record.get('sources') or not record.get('verified_at') or not record['valid_from'] <= day <= record['valid_until']:
        raise DataError('交易日历没有覆盖目标日期；请更新交易所年度休市安排')
    closures = record['closures']

    def opened(d):
        return d.weekday() < 5 and not any(a <= d.isoformat() <= b for a, b in closures)

    prev = target - timedelta(days=1)
    while prev.year == target.year and not opened(prev):
        prev -= timedelta(days=1)
    previous = prev.isoformat() if prev.year == target.year else record['previous_year_last_session']
    return {
        'date': day,
        'is_open': opened(target),
        'previous': previous,
        'source': record['sources'],
        'calendar_valid_until': record['valid_until'],
    }


def next_exchange_session(day):
    """Read only through the first verified successor, including across annual files."""
    cursor = date.fromisoformat(day)
    while True:
        cursor += timedelta(days=1)
        if exchange_calendar(cursor.isoformat())['is_open']:
            return cursor.isoformat()
