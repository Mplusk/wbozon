"""Read-only, bounded Instagram analytics projection from the factory's n8n tables."""
import json
import math
import os
import re
import subprocess
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timezone

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import content_factory

QUEUE = content_factory.QUEUE_ID
INSIGHTS = '33HL82HdZTz3dFvR'
MAX_ROWS = 2000
MAX_BYTES = 1024 * 1024
TIMEOUT = 25


def _page(token, table, cursor=None):
    if table not in (QUEUE, INSIGHTS):
        raise ValueError('Unknown table')
    url = content_factory.BASE + 'data-tables/' + table + '/rows?limit=100'
    if table == QUEUE:
        url += '&sortBy=createdAt%3Adesc'
    if cursor is not None:
        if not isinstance(cursor, str) or not re.fullmatch(r'[!-~]{1,512}', cursor):
            raise ValueError('Invalid cursor')
        url += '&cursor=' + urllib.parse.quote(cursor, safe='')
    req = urllib.request.Request(url, headers={'X-N8N-API-KEY':token, 'Accept':'application/json'})
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), content_factory._NoRedirect())
    with opener.open(req, timeout=3) as response:
        raw = response.read(MAX_BYTES + 1)
    if len(raw) > MAX_BYTES:
        raise ValueError('Response too large')
    return json.loads(raw)


def _all(token, table):
    rows, seen, cursor = [], set(), None
    while True:
        page = _page(token, table, cursor)
        data = page.get('data')
        if not isinstance(data, list) or len(data) > 100 or any(not isinstance(x, dict) for x in data):
            raise ValueError('Invalid rows')
        rows.extend(data)
        cursor = page.get('nextCursor')
        if cursor is None:
            return rows, False
        if not isinstance(cursor, str) or cursor in seen:
            raise ValueError('Invalid cursor')
        if len(rows) >= MAX_ROWS or len(seen) >= 19:
            return rows, True
        seen.add(cursor)


def _date(value):
    if not isinstance(value, str) or len(value) > 40:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if parsed.tzinfo is None:
            return None
        return parsed.astimezone(timezone.utc).isoformat()
    except ValueError:
        return None


def _id(value):
    return isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,31}', value) is not None


def _insight(row, now):
    account = row.get('instagram_account_id')
    sampled, since, until = (_date(row.get(k)) for k in ('sampled_at','since','until'))
    if not _id(account) or not sampled or not since or not until:
        return None
    try:
        days = json.loads(row.get('reach_days_json', '[]'))
        if not isinstance(days, list) or len(days) > 31:
            return None
        points = []
        for point in days:
            at = _date(point.get('end_time')) if isinstance(point, dict) else None
            value = point.get('value') if isinstance(point, dict) else None
            if not at or type(value) is not int or value < 0 or value > 2**53-1:
                return None
            points.append({'end_time':at,'value':value})
        if len({x['end_time'] for x in points}) != len(points):
            return None
    except (ValueError, TypeError):
        return None
    views = row.get('views_total')
    if type(views) not in (int, float) or not math.isfinite(views) or views < 0 or views > 2**53-1 or int(views) != views:
        views = None
    else:
        views = int(views)
    age = (now - datetime.fromisoformat(sampled)).total_seconds()
    return {'instagram_account_id':account, 'sampled_at':sampled, 'since':since, 'until':until,
            'reach_days_json':json.dumps(points, separators=(',',':')), 'views_total':views,
            'reach_status':'ok' if row.get('reach_status') == 'ok' else 'unavailable',
            'views_status':'ok' if row.get('views_status') == 'ok' and views is not None else 'unavailable',
            'stale':age < -300 or age > 48*3600}


def collect(token, now=None):
    now = now or datetime.now(timezone.utc)
    result = {'publications':{'status':'unavailable','items':[],'has_more':False},
              'insights':{'status':'unavailable','accounts':[],'has_more':False}}
    try:
        rows, partial = _all(token, QUEUE)
        items = []
        for row in rows:
            date = _date(row.get('published_at'))
            account = row.get('instagram_account_id')
            post = row.get('post_id')
            if row.get('status') == 'published' and date and _id(account) and _id(post):
                media = row.get('media_type')
                items.append({'account_id':account,'published_at':date,
                              'media_type':media if media in ('image','reel') else 'other','post_id':post})
        result['publications'] = {'status':'available','items':items,'has_more':partial}
    except Exception:
        pass
    try:
        rows, partial = _all(token, INSIGHTS)
        counts = {}
        for row in rows:
            key = row.get('instagram_account_id')
            if _id(key):
                counts[key] = counts.get(key, 0) + 1
        entries = [_insight(row, now) for row in rows if counts.get(row.get('instagram_account_id')) == 1]
        result['insights'] = {'status':'available','accounts':[entry for entry in entries if entry is not None],
                              'has_more':partial}
    except Exception:
        pass
    return result


def snapshot(vault):
    unavailable = {'publications':{'status':'unavailable','items':[],'has_more':False},
                   'insights':{'status':'unavailable','accounts':[],'has_more':False}}
    try:
        token = content_factory._token(vault)
        if not token:
            return unavailable
        process = subprocess.run([sys.executable, '-B', '-I', os.path.abspath(__file__), '--worker'],
                                 input=token.encode('ascii'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=TIMEOUT, check=False, env={'PATH':os.defpath})
        if process.returncode or len(process.stdout) > MAX_BYTES:
            return unavailable
        result = json.loads(process.stdout)
        if not isinstance(result, dict) or set(result) != set(unavailable):
            return unavailable
        return content_factory._redact(result, token)
    except Exception:
        return unavailable


if __name__ == '__main__' and sys.argv[1:] == ['--worker']:
    try:
        import signal
        signal.alarm(TIMEOUT - 1)
        key = sys.stdin.buffer.read(2049).decode('ascii')
        if not re.fullmatch(r'[!-~]{16,2048}', key):
            raise ValueError('Invalid key')
        sys.stdout.write(json.dumps(collect(key), ensure_ascii=True))
    except Exception:
        raise SystemExit(1) from None
