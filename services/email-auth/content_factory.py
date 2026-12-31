"""Read-only, narrowly scoped status view of the existing n8n content factory.

Only GET requests to this installation and fixed resources are supported.  n8n's
public API may not be available for every installation or API-key scope; such
failures are represented as unavailable, never as empty successful results.
"""
import json
import math
import os
import re
import stat
import subprocess
import sys
import urllib.error
import urllib.request
from collections import Counter
from urllib.parse import quote

BASE = 'https://n8n.gamelife.shop/api/v1/'
WORKFLOW_ID = 'zWAbNcKhgzOX2PZq'
QUEUE_ID = 'IeU0DQdy1Qq33yxz'
IDEAS_ID = 'fWb8j5VxtlQaEsjP'
BUDGET_ID = 'kUd3G9ZAaqVWWcdI'
PRODUCTS_ID = 'zqJFSqVbdYPdfVLO'
PRODUCTS_PATH = 'data-tables/' + PRODUCTS_ID + '/rows?limit=100'
_PRODUCT_PHOTO = re.compile(
    r'https://(?:[a-zA-Z0-9-]+\.)*(?:ozone\.ru|ozon\.ru|sidzen\.shop)/[^\s\\\x00-\x1f\x7f]+',
    re.ASCII | re.IGNORECASE)
MAX_BYTES = 262144  # projected worker output
MAX_HTTP_BYTES = 2 * 1024 * 1024  # unprojected API responses
TIMEOUT = 3
WALL_TIMEOUT = 12


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _request(path, token):
    # The caller cannot supply URLs, paths, methods, headers, or query strings.
    if path not in (
        'workflows/' + WORKFLOW_ID,
        'data-tables/' + QUEUE_ID + '/rows?limit=50&sortBy=createdAt%3Adesc',
        'data-tables/' + IDEAS_ID + '/rows?limit=50&sortBy=createdAt%3Adesc',
        'data-tables/' + BUDGET_ID + '/rows?limit=50',
    ) and path != PRODUCTS_PATH and not re.fullmatch(re.escape(PRODUCTS_PATH) + r'&cursor=(?:[A-Za-z0-9_.~-]|%[0-9A-F]{2}){1,1536}', path):
        raise ValueError('Unsupported resource')
    req = urllib.request.Request(BASE + path, headers={
        'X-N8N-API-KEY': token, 'Accept': 'application/json'}, method='GET')
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
    with opener.open(req, timeout=TIMEOUT) as response:
        raw = response.read(MAX_HTTP_BYTES + 1)
        if len(raw) > MAX_HTTP_BYTES:
            raise ValueError('Response too large')
        return json.loads(raw.decode('utf-8'))


def _text(value, limit=200, token=''):
    if not isinstance(value, str):
        return ''
    # Redact before truncation: a cut through a secret must not expose its prefix.
    return (value.replace(token, '[скрыто]') if token else value)[:limit]


def _token(vault):
    # Values are never rendered, returned to clients, or included in errors.
    token = None
    if vault is not None:
        try:
            entry = vault.read('n8n')
            if isinstance(entry, dict):
                token = entry.get('api_key')
        except Exception:
            raise RuntimeError('Vault unavailable') from None
    return token if isinstance(token, str) and re.fullmatch(r'[!-~]{16,2048}', token) else None


def _rows(value):
    if not isinstance(value, dict) or not isinstance(value.get('data'), list):
        raise ValueError('Unexpected response')
    if any(not isinstance(row, dict) for row in value['data']):
        raise ValueError('Unexpected row')
    return value['data'][:50]


def _redact(value, token):
    if isinstance(value, str):
        return value.replace(token, '[скрыто]')
    if isinstance(value, list):
        return [_redact(item, token) for item in value]
    if isinstance(value, dict):
        return {key: _redact(item, token) for key, item in value.items()}
    return value


def _product_catalog(token):
    """Return only uniquely identifiable, usable cards from the workflow's table."""
    rows = []
    cursors = set()
    path = PRODUCTS_PATH
    while True:
        page = _request(path, token)
        batch = page.get('data')
        if not isinstance(batch, list) or len(batch) > 100 or any(not isinstance(row, dict) for row in batch):
            raise ValueError('Unexpected product rows')
        rows.extend(batch)
        cursor = page.get('nextCursor')
        if cursor is None:
            break
        if (not isinstance(cursor, str) or not re.fullmatch(r'[!-~]{1,512}', cursor)
                or cursor in cursors or len(cursors) >= 19):
            raise ValueError('Incomplete product catalog')
        cursors.add(cursor)
        path = PRODUCTS_PATH + '&cursor=' + quote(cursor, safe='')
    counts = Counter(r['product_key'] for r in rows if isinstance(r.get('product_key'), str))
    items = []
    for row in rows:
        key, name, facts, photo = (row.get(k) for k in ('product_key','product_name','verified_facts','reference_image_url'))
        if (isinstance(key, str) and re.fullmatch(r'[A-Za-z0-9:_-]{1,100}', key) and counts[key] == 1
                and (':' not in key or key.split(':', 1)[0].casefold() in ('ozon', 'site', 'avito'))
                and row.get('status') in ('pilot','active')
                and isinstance(name, str) and name.strip() and len(name) <= 200
                and isinstance(facts, str) and facts.strip() and len(facts) <= 8000
                and isinstance(photo, str) and len(photo) <= 2048 and photo.startswith('https://')
                and _PRODUCT_PHOTO.fullmatch(photo) and '\ufeff' not in photo and not any(c.isspace() for c in photo)):
            items.append({'key':key, 'name':name.strip()})
    return sorted(items, key=lambda item: (item['name'].casefold(), item['key']))


def _published_config(workflow):
    """Use only the version verified by the API as published."""
    config = {'status': 'unavailable', 'timezone': None, 'generation_time': None,
              'poll_cron': None, 'models': {'text': None, 'image': None, 'video': None},
              'instagram_account': None}
    if not isinstance(workflow, dict) or workflow.get('active') is not True:
        return config
    active = workflow.get('activeVersionId')
    draft = workflow.get('versionId')
    if not isinstance(active, str) or not active:
        return config
    published = workflow.get('activeVersion')
    if isinstance(published, dict) and published.get('versionId') == active:
        nodes = published.get('nodes')
        connections = published.get('connections')
    elif active == draft:
        nodes = workflow.get('nodes')
        connections = workflow.get('connections')
    else:
        return config
    settings = workflow.get('settings')
    if not isinstance(nodes, list):
        return config
    config['status'] = 'partial'
    if active == draft and isinstance(settings, dict) and settings.get('timezone') == 'Europe/Moscow':
        config['timezone'] = 'Europe/Moscow'

    def node(name, node_type):
        matches = [n for n in nodes if isinstance(n, dict) and n.get('name') == name and n.get('type') == node_type]
        return matches[0] if len(matches) == 1 and matches[0].get('disabled') is not True else {}

    reader_node = node('Модели из кабинета', 'n8n-nodes-base.httpRequest')
    reader = reader_node.get('parameters', {})
    validator = node('Проверить выбор моделей', 'n8n-nodes-base.code')
    def routes_to(source, target, output=0):
        edge = {'node':target, 'type':'main', 'index':0}
        branch = connections.get(source) if isinstance(connections, dict) else None
        outputs = branch.get('main') if isinstance(branch, dict) else None
        return isinstance(outputs, list) and output < len(outputs) and outputs[output] == [edge]
    reads_selection = (reader_node.get('id') == 'cf-model-read-v1' and validator.get('id') == 'cf-model-guard-v1'
                       and isinstance(reader, dict) and reader.get('url') == 'https://3dprinta.shop/api/content-factory/selected-models'
                       and reader.get('method', 'GET') == 'GET'
                       and routes_to('Модели из кабинета', 'Проверить выбор моделей')
                       and routes_to('Проверить выбор моделей', 'Товар'))

    schedule = node('Генерация — 10:00 МСК', 'n8n-nodes-base.scheduleTrigger')
    params = schedule.get('parameters', {})
    intervals = params.get('rule', {}).get('interval', []) if isinstance(params, dict) and isinstance(params.get('rule'), dict) else []
    if isinstance(intervals, list) and len(intervals) == 1 and isinstance(intervals[0], dict):
        rule = intervals[0]
        hour, minute = rule.get('triggerAtHour'), rule.get('triggerAtMinute', 0)
        if (rule.get('field', 'days') == 'days' and type(rule.get('daysInterval', 1)) is int and rule.get('daysInterval', 1) == 1
                and type(hour) is int and 0 <= hour <= 23 and type(minute) is int and 0 <= minute <= 59):
            config['generation_time'] = f'{hour:02d}:{minute:02d}'

    poll = node('Публикация — проверка каждые 5 минут', 'n8n-nodes-base.scheduleTrigger')
    params = poll.get('parameters', {})
    intervals = params.get('rule', {}).get('interval', []) if isinstance(params, dict) and isinstance(params.get('rule'), dict) else []
    if isinstance(intervals, list) and len(intervals) == 1 and intervals[0] == {'field': 'cronExpression', 'expression': '*/5 * * * *'}:
        config['poll_cron'] = '*/5 * * * *'

    for name, node_type, slot, pattern in (
        ('OpenAI — идея и текст', '@n8n/n8n-nodes-langchain.openAi', 'text', r'gpt-[a-zA-Z0-9][a-zA-Z0-9.\-]{0,60}'),
        ('Gemini — изображение', '@n8n/n8n-nodes-langchain.googleGemini', 'image', r'models/gemini-[a-zA-Z0-9][a-zA-Z0-9.\-]{0,60}'),
    ):
        params = node(name, node_type).get('parameters', {})
        model = params.get('modelId', {}) if isinstance(params, dict) else {}
        value = model.get('value') if isinstance(model, dict) and model.get('mode') == 'id' else None
        if isinstance(value, str) and re.fullmatch(pattern, value):
            config['models'][slot] = value
        if not (isinstance(value, str) and value.startswith('=') and
                'Проверить выбор моделей' in value and '.first().json.models.' + slot in value):
            reads_selection = False
    video = node('Gemini Omni — видео', 'n8n-nodes-base.httpRequest').get('parameters', {})
    body = video.get('jsonBody') if isinstance(video,dict) else None
    config['reads_selected_models'] = bool(reads_selection and isinstance(body,str) and body.startswith('=') and
                                          'Проверить выбор моделей' in body and '.first().json.models.video' in body)
    switch = node('Изображение через OpenAI?', 'n8n-nodes-base.if')
    openai_image = node('OpenAI — изображение', '@n8n/n8n-nodes-langchain.openAi')
    params = openai_image.get('parameters', {})
    expression = "={{ $('Проверить выбор моделей').first().json.models.image }}"
    config['reads_openai_image'] = bool(
        config['reads_selected_models'] and switch.get('id') == 'cf-i-provider-switch'
        and openai_image.get('id') == 'cf-i-openai-edit' and isinstance(params, dict)
        and params.get('resource') == 'image' and params.get('operation') == 'edit'
        and isinstance(params.get('modelId'), dict) and params['modelId'].get('value') == expression
        and routes_to('Получить фото товара', 'Изображение через OpenAI?')
        and routes_to('Изображение через OpenAI?', 'OpenAI — изображение', 0)
        and routes_to('Изображение через OpenAI?', 'Gemini — изображение', 1)
        and routes_to('OpenAI — изображение', 'Привести изображение к JPEG')
        and routes_to('Gemini — изображение', 'Привести изображение к JPEG'))
    destination = "={{ $('План публикации').first().json.instagram_account_id }}"
    worker_path = ('Instagram — проверять подключения', 'Взять профиль на проверку', 'Есть профиль на проверку?',
                   'Meta — проверить профиль', 'Meta — проверить доступ к публикации', 'Сохранить проверку профиля')
    def accounts_header(name, version):
        params = node(name, 'n8n-nodes-base.httpRequest').get('parameters', {})
        return (params.get('sendHeaders') is True and params.get('headerParameters', {}).get('parameters') ==
                [{'name':'X-Content-Factory-Accounts', 'value':version}])
    def protocol(version):
        return all(accounts_header(name, version) for name in ('Модели из кабинета', 'Получить задачу по расписанию'))
    config['routes_instagram_accounts'] = bool(
        (protocol('1') or protocol('2') or protocol('3'))
        and all(node(name, 'n8n-nodes-base.dataTable').get('parameters', {}).get('columns', {}).get('value', {}).get('instagram_account_id') == destination
                for name in ('В очередь — изображение', 'В очередь — видео'))
        and all(routes_to(source, target) for source, target in zip(worker_path, worker_path[1:]))
        and all(node(name, 'n8n-nodes-base.httpRequest').get('credentials', {}).get('httpTemplatedCustomAuth', {}).get('id') == '13Uj0IpN21zaZk8a'
                for name in worker_path[3:5])
        and node(worker_path[0], 'n8n-nodes-base.scheduleTrigger').get('parameters', {}).get('rule', {}).get('interval') ==
            [{'field':'cronExpression','expression':'2-59/5 * * * *'}])
    minute = [{'field':'cronExpression', 'expression':'* * * * *'}]
    config['per_profile_schedules'] = bool(
        config['routes_instagram_accounts'] and (protocol('2') or protocol('3'))
        and all(node(name,'n8n-nodes-base.scheduleTrigger').get('parameters', {}).get('rule', {}).get('interval') == minute
                for name in ('Генерация — проверка каждую минуту', 'Публикация — проверка каждую минуту'))
        and all(accounts_header(name, '3' if protocol('3') else '2') for name in ('Получить блокировку бюджета','Подтвердить запуск по расписанию',
                                                         'Подтвердить резерв бюджета','Снять блокировку бюджета'))
        and routes_to('Зарезервировать расход', 'Подтвердить резерв бюджета'))
    if config['per_profile_schedules']:
        config['poll_cron'] = '* * * * *'
    product_node = node('Товар', 'n8n-nodes-base.dataTable')
    lookup = product_node.get('parameters', {})
    config['product_schedules'] = bool(
        config['per_profile_schedules'] and protocol('3') and
        lookup.get('dataTableId', {}).get('value') == PRODUCTS_ID and lookup.get('limit') == 2
        and product_node.get('alwaysOutputData') is True and
        routes_to('Товар', 'Проверить карточку товара') and
        node('Проверить карточку товара', 'n8n-nodes-base.code') and
        routes_to('Проверить карточку товара', 'План публикации'))
    return config


def _unavailable():
    return {
        'status': 'not_configured',
        'workflow': {'status': 'unknown', 'active_version': None, 'config': _published_config(None)},
        'queue': {'status': 'unavailable', 'items': [], 'has_more': False},
        'ideas': {'status': 'unavailable', 'items': [], 'has_more': False},
        'products': {'status': 'unavailable', 'items': []},
        'budget': {'status': 'unavailable', 'monthly_budget_usd': None, 'enabled': None},
        'metrics': {'status': 'unavailable'},
    }
def _collect(token):
    result = _unavailable()
    result['status'] = 'unavailable'
    successes = 0
    try:
        obj = _request('workflows/' + WORKFLOW_ID, token)
        if isinstance(obj, dict) and type(obj.get('active')) is bool:
            result['workflow']['status'] = 'active' if obj['active'] else 'inactive'
            version = obj.get('activeVersionId')
            if obj['active'] is True and isinstance(version, str) and re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', version):
                result['workflow']['active_version'] = version
            result['workflow']['config'] = _published_config(obj)
            successes += 1
    except Exception:
        pass
    try:
        page = _request('data-tables/' + QUEUE_ID + '/rows?limit=50&sortBy=createdAt%3Adesc', token)
        rows = _rows(page)
        result['queue'] = {'status': 'available', 'items': [{
            'status': _text(r.get('status'), 40, token),
            'media_type': _text(r.get('media_type'), 40, token),
            'scheduled_at': _text(r.get('scheduled_at'), 40, token),
            'instagram_account_id': _text(r.get('instagram_account_id'), 32, token),
        } for r in rows], 'has_more': bool(page.get('nextCursor'))}
        successes += 1
    except Exception:
        pass
    try:
        page = _request('data-tables/' + IDEAS_ID + '/rows?limit=50&sortBy=createdAt%3Adesc', token)
        rows = _rows(page)
        result['ideas'] = {'status': 'available', 'items': [{
            'title': _text(r.get('title'), 200, token), 'format': _text(r.get('format'), 40, token),
            'status': _text(r.get('status'), 40, token), 'createdAt': _text(r.get('createdAt'), 40, token),
        } for r in rows], 'has_more': bool(page.get('nextCursor'))}
        successes += 1
    except Exception:
        pass
    try:
        rows = _rows(_request('data-tables/' + BUDGET_ID + '/rows?limit=50', token))
        pilot = next((r for r in rows if r.get('setting_key') == 'pilot'), None)
        amount = pilot.get('monthly_budget_usd') if pilot else None
        if type(amount) in (int, float) and math.isfinite(amount) and amount >= 0:
            enabled = pilot.get('enabled')
            result['budget'] = {'status': 'available', 'monthly_budget_usd': amount,
                                'enabled': enabled if type(enabled) is bool else None}
            successes += 1
    except Exception:
        pass
    if result['workflow']['config'].get('product_schedules'):
        try:
            result['products'] = {'status':'available', 'items':_product_catalog(token)}
        except Exception:
            pass
    if successes:
        result['status'] = 'ok'
    return _redact(result, token)


def snapshot(vault=None):
    """Bound provider access to one child across portal workers, or fail closed.

    The persistent lock belongs beside the private vault DB; it is never
    removed while workers can be running. Unsupported platforms fail closed.
    """
    result = _unavailable()
    try:
        token = _token(vault)
    except Exception:
        result['status'] = 'unavailable'
        return result
    if not token:
        return result
    result['status'] = 'unavailable'
    try:
        import fcntl
        if vault is None or not isinstance(getattr(vault, 'path', None), str):
            return result
        directory = os.path.dirname(os.path.abspath(vault.path))
        lock_path = os.path.join(directory, '.content-factory-read.lock')
        fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW | os.O_CLOEXEC, 0o600)
        try:
            info = os.fstat(fd)
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.geteuid() or info.st_mode & 0o077:
                return result
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return result
            try:
                proc = subprocess.run([sys.executable, '-I', os.path.abspath(__file__), '--worker'],
                    input=token.encode('ascii'), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    timeout=WALL_TIMEOUT, check=False, env={'PATH': os.defpath}, pass_fds=(fd,))
                if proc.returncode != 0 or len(proc.stdout) > MAX_BYTES:
                    return result
                decoded = json.loads(proc.stdout.decode('utf-8'))
                if not isinstance(decoded, dict) or decoded.get('status') not in ('ok', 'unavailable'):
                    return result
                return _redact(decoded, token)
            finally:
                fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)
    except Exception:
        return result


if __name__ == '__main__' and sys.argv[1:] == ['--worker']:
    try:
        import signal
        # Keep the deadline even if the web worker dies and can no longer reap us.
        signal.alarm(WALL_TIMEOUT)
        key = sys.stdin.buffer.read(2049).decode('ascii')
        if not re.fullmatch(r'[!-~]{16,2048}', key):
            raise ValueError('Invalid token')
        sys.stdout.write(json.dumps(_collect(key), ensure_ascii=True))
    except Exception:
        raise SystemExit(1) from None
