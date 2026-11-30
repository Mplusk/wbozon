"""Persist the content-factory schedule in the portal's encrypted vault.

The caller must first connect and verify the n8n runtime. Saving a schedule
alone does not modify triggers or already queued publications.
"""
import json
import hmac
import hashlib
import re
import secrets
import sqlite3
import os
import stat
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

SLOT = 'content_factory_live_schedule'
CLAIM_TOKEN_SLOT = 'content_factory_schedule_claim_token'
ACTIVATION_SLOT = 'content_factory_schedule_activation'
MAX_REVISION = 2**53 - 1
FACTORY_ID = 'zWAbNcKhgzOX2PZq'


class UnreachableSchedule(ValueError):
    """The first nominal scheduler check cannot precede publication."""


def _require_reachable_schedule(generation_time, publication_time):
    gh, gm = map(int, generation_time.split(':'))
    ph, pm = map(int, publication_time.split(':'))
    generation = gh * 60 + gm
    publication = ph * 60 + pm
    if publication <= generation:
        publication += 24 * 60
    first_check = ((generation + 4) // 5) * 5
    if publication <= first_check:
        raise UnreachableSchedule('Publication must follow the first scheduler check')


def _vault_identity(vault):
    path = os.path.abspath(vault.path)
    flags = os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
    fd = os.open(path, flags)
    try:
        info = os.fstat(fd)
        observed = os.stat(path, follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not os.path.samestat(info, observed):
            raise ValueError('Invalid vault identity')
        return {'device': info.st_dev, 'inode': info.st_ino}
    finally:
        os.close(fd)


def _identity_path(vault):
    return os.path.join(os.path.dirname(os.path.abspath(vault.path)), 'schedule-private', 'vault-identity.json')


def _identity_dir(directory):
    info = os.lstat(directory)
    if not stat.S_ISDIR(info.st_mode) or (os.name != 'nt' and (info.st_uid != os.geteuid() or info.st_mode & 0o077)):
        raise ValueError('Invalid schedule state directory')
    if os.name == 'nt': return None
    fd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW)
    if not os.path.samestat(info, os.fstat(fd)):
        os.close(fd)
        raise ValueError('Schedule state directory changed')
    return fd


def identity_current(vault):
    directory_fd = None
    try:
        path = _identity_path(vault)
        directory = os.path.dirname(path)
        directory_fd = _identity_dir(directory)
        flags = os.O_RDONLY | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
        fd = os.open('vault-identity.json', flags, dir_fd=directory_fd) if directory_fd is not None else os.open(path, flags)
        with os.fdopen(fd, 'rb') as stream:
            info = os.fstat(stream.fileno())
            if (not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_size > 256
                    or (os.name != 'nt' and (info.st_uid != os.geteuid() or info.st_mode & 0o077))):
                return False
            saved = json.loads(stream.read(257))
        if directory_fd is not None and not os.path.samestat(os.fstat(directory_fd), os.stat(directory, follow_symlinks=False)):
            return False
        return saved == _vault_identity(vault)
    except (OSError, ValueError, TypeError, UnicodeError):
        return False
    finally:
        if directory_fd is not None: os.close(directory_fd)


def initialize_identity(vault):
    """Create the non-restored identity once; never overwrite a mismatch."""
    path = _identity_path(vault)
    directory = os.path.dirname(path)
    try: os.mkdir(directory, 0o700)
    except FileExistsError: pass
    directory_fd = _identity_dir(directory)
    try:
        value = _vault_identity(vault)
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, 'O_CLOEXEC', 0) | getattr(os, 'O_NOFOLLOW', 0)
        try:
            fd = os.open('vault-identity.json', flags, 0o600, dir_fd=directory_fd) if directory_fd is not None else os.open(path, flags, 0o600)
        except FileExistsError:
            if not identity_current(vault): raise ValueError('Restored vault requires reconciliation')
            return
        with os.fdopen(fd, 'wb') as stream:
            stream.write(json.dumps(value, separators=(',', ':')).encode('ascii'))
            stream.flush()
            os.fsync(stream.fileno())
        if directory_fd is not None:
            if not os.path.samestat(os.fstat(directory_fd), os.stat(directory, follow_symlinks=False)):
                raise ValueError('Schedule state directory changed')
            os.fsync(directory_fd)
    finally:
        if directory_fd is not None: os.close(directory_fd)
    if not identity_current(vault): raise ValueError('Vault identity changed')


def create_claim_token(vault):
    """Create one independent bearer, retained only in the encrypted vault."""
    token = secrets.token_urlsafe(32)
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT 1 FROM vault WHERE provider=?', (CLAIM_TOKEN_SLOT,)).fetchone():
            raise ValueError('Schedule claim credential already exists')
        nonce = secrets.token_bytes(12)
        payload = json.dumps({'token': token}, separators=(',', ':')).encode()
        blob = nonce + vault.aead.encrypt(nonce, payload, CLAIM_TOKEN_SLOT.encode())
        db.execute('INSERT INTO vault VALUES (?,?)', (CLAIM_TOKEN_SLOT, blob))
        db.commit()


def authenticate_claim(vault, header):
    if not isinstance(header, str) or not re.fullmatch(r'Bearer [A-Za-z0-9_-]{43}', header):
        return False
    try:
        value = vault.read(CLAIM_TOKEN_SLOT)
        token = value.get('token') if isinstance(value, dict) else None
        return isinstance(token, str) and hmac.compare_digest(token, header[7:])
    except Exception:
        return False


def activation(vault):
    """Return a valid activation marker, or None if disabled or invalid."""
    try:
        if not identity_current(vault): return None
        value = vault.read(ACTIVATION_SLOT)
        if not isinstance(value, dict) or set(value) != {'runtime', 'edit_version'} or value['runtime'] is not True:
            return None
        version = value['edit_version']
        if version is not None and (not isinstance(version, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', version)):
            return None
        credential = vault.read(CLAIM_TOKEN_SLOT)
        token = credential.get('token') if isinstance(credential, dict) else None
        if not isinstance(token, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token) or read(vault) is None:
            return None
        return {'runtime': True, 'edit_version': version} if identity_current(vault) else None
    except Exception:
        return None


def restore_blocked(vault):
    try:
        return vault.read(ACTIVATION_SLOT) is not None and not identity_current(vault)
    except Exception:
        return True


def activate_runtime(vault):
    """Activate only the protected runtime after schedule and token exist."""
    if activation(vault) is not None: return
    if vault.read(ACTIVATION_SLOT) is not None: raise ValueError('Invalid activation marker')
    value = vault.read(CLAIM_TOKEN_SLOT)
    if read(vault) is None or not isinstance(value, dict) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', value.get('token', '')):
        raise ValueError('Schedule bootstrap incomplete')
    initialize_identity(vault)
    payload = json.dumps({'runtime': True, 'edit_version': None}, separators=(',', ':')).encode()
    nonce = secrets.token_bytes(12)
    blob = nonce + vault.aead.encrypt(nonce, payload, ACTIVATION_SLOT.encode())
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('INSERT OR IGNORE INTO vault VALUES (?,?)', (ACTIVATION_SLOT, blob))
        db.commit()
    if activation(vault) is None: raise ValueError('Invalid activation marker')


def activate_edit(vault, verified_version):
    """Record a graph version after the caller verifies it is published."""
    current = activation(vault)
    if current is None or not isinstance(verified_version, str) or not re.fullmatch(r'[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}', verified_version):
        raise ValueError('Verified runtime and graph version required')
    vault.save(ACTIVATION_SLOT, {'runtime': True, 'edit_version': verified_version})


def activate_edit_for_reviewed_graph(vault, workflow, reviewed_sha256):
    """Enable editing only when live published graph matches a reviewed hash."""
    if (not isinstance(workflow, dict) or workflow.get('id') != FACTORY_ID
            or workflow.get('active') is not True or workflow.get('versionId') != workflow.get('activeVersionId')
            or not isinstance(workflow.get('nodes'), list) or not isinstance(workflow.get('connections'), dict)
            or not isinstance(workflow.get('settings'), dict)
            or not isinstance(reviewed_sha256, str) or not re.fullmatch(r'[0-9a-f]{64}', reviewed_sha256)):
        raise ValueError('Published graph unavailable')
    graph = {key: workflow[key] for key in ('nodes', 'connections', 'settings')}
    raw = json.dumps(graph, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False).encode('ascii')
    if not hmac.compare_digest(hashlib.sha256(raw).hexdigest(), reviewed_sha256):
        raise ValueError('Published graph differs from reviewed graph')
    if (workflow['settings'].get('timezone') != 'Europe/Moscow'
            or workflow['settings'].get('executionOrder') != 'v1'):
        raise ValueError('Unexpected workflow settings')
    nodes = workflow['nodes']
    def one(name, node_type):
        matching = [node for node in nodes if isinstance(node, dict) and node.get('name') == name]
        if len(matching) != 1 or matching[0].get('type') != node_type: raise ValueError('Unexpected schedule node')
        return matching[0]
    def edge(source, index, target):
        main = workflow['connections'].get(source, {}).get('main', [])
        if len(main) <= index or main[index] != [{'node': target, 'type': 'main', 'index': 0}]:
            raise ValueError('Unexpected schedule connection')
    multi = any(n.get('name') == 'Получить блокировку бюджета' for n in nodes)
    product_graph = any(n.get('name') == 'Проверить карточку товара' for n in nodes)
    protocol = '3' if product_graph else '2'
    if product_graph:
        if not multi:
            raise ValueError('Account scheduler required for product selection')
        claim = "$('Получить задачу по расписанию')"
        manual = "$('Модели из кабинета').first().json"
        selected = f'({claim}.isExecuted ? {claim}.first().json : {manual})'
        key = '={{ ' + selected + '.product_key }}'
        table = one('Товар', 'n8n-nodes-base.dataTable')
        query = table.get('parameters', {})
        if (table.get('alwaysOutputData') is not True or table.get('disabled') or query.get('operation') != 'get'
                or query.get('dataTableId', {}).get('value') != 'zqJFSqVbdYPdfVLO'
                or query.get('returnAll') is not False or query.get('limit') != 2
                or query.get('filters', {}).get('conditions') != [{'keyName':'product_key','condition':'eq','keyValue':key}]):
            raise ValueError('Unexpected product lookup')
        check = one('Проверить карточку товара', 'n8n-nodes-base.code')
        script = check['parameters'].get('jsCode', '')
        if check.get('disabled') or hashlib.sha256(script.encode()).hexdigest() != 'ca28b69cf9daf9bd0d7952cec5cd4cb45ecfc1c9474f0cfaad485997b73362e0':
            raise ValueError('Unexpected product eligibility check')
        edge('Проверить выбор моделей', 0, 'Товар')
        edge('Товар', 0, 'Проверить карточку товара')
        edge('Проверить карточку товара', 0, 'План публикации')
        plan = one('План публикации', 'n8n-nodes-base.set')['parameters']['assignments']['assignments']
        for field in ('scheduled_at','media_type'):
            expected = '={{ (' + claim + '.isExecuted ? ' + claim + '.first().json : ' + manual + '.manual_plan).' + field + ' }}'
            if [a.get('value') for a in plan if a.get('name') == field] != [expected]:
                raise ValueError('Unexpected profile calendar binding')
        rejection = one('Видео отклонено', 'n8n-nodes-base.dataTable')
        if (rejection.get('disabled') or workflow['connections'].get('Видео отклонено', {}).get('main') not in (None, [], [[]])
                or rejection['parameters']['columns']['value'].get('status') != 'needs_attention'):
            raise ValueError('Rejected video must stop before queueing')
        for name in ('Модели из кабинета','Получить задачу по расписанию'):
            p = one(name, 'n8n-nodes-base.httpRequest')['parameters']
            if p.get('sendHeaders') is not True or p.get('headerParameters', {}).get('parameters') != [{'name':'X-Content-Factory-Accounts','value':'3'}]:
                raise ValueError('Unexpected product protocol')
    gen = 'Генерация — проверка каждую минуту' if multi else 'Генерация — проверка каждые 5 минут'
    pub = 'Публикация — проверка каждую минуту' if multi else 'Публикация — проверка каждые 5 минут'
    cron = [{'field': 'cronExpression', 'expression': '* * * * *' if multi else '*/5 * * * *'}]
    for name in (gen, pub):
        node = one(name, 'n8n-nodes-base.scheduleTrigger')
        if node.get('disabled') is True or node.get('parameters', {}).get('rule', {}).get('interval') != cron:
            raise ValueError('Unexpected schedule trigger')
    if one('Генерация — 10:00 МСК', 'n8n-nodes-base.scheduleTrigger').get('disabled') is not True:
        raise ValueError('Original schedule still enabled')
    for name, suffix in (('Получить задачу по расписанию', 'claim'),
                         ('Подтвердить запуск по расписанию', 'begin'),
                         ('Отметить успешную постановку в очередь', 'finish'),
                         ('Отметить занятую дату', 'skip')):
        node = one(name, 'n8n-nodes-base.httpRequest')
        params = node.get('parameters', {})
        credential = node.get('credentials', {}).get('httpTemplatedCustomAuth', {})
        if (node.get('disabled') is True or params.get('method') != 'POST'
                or params.get('url') != 'https://3dprinta.shop/api/content-factory/schedule/' + suffix
                or credential.get('id') != 'cfSchedClaimV01' or credential.get('name') != 'SIDZEN CF Schedule Claim'):
            raise ValueError('Unexpected schedule credential or endpoint')
    guard = one('Проверить дату в очереди', 'n8n-nodes-base.dataTable')
    params = guard.get('parameters', {})
    day = "DateTime.fromISO($('План публикации').first().json.scheduled_at, {setZone: true}).setZone('Europe/Moscow').startOf('day')"
    accounts_graph = any(n.get('name') == 'Взять профиль на проверку' for n in nodes)
    destination = "={{ $('План публикации').first().json.instagram_account_id }}" if accounts_graph else '17841424373107722'
    filters = [
        {'keyName': 'instagram_account_id', 'condition': 'eq', 'keyValue': destination},
        {'keyName': 'scheduled_at', 'condition': 'gte', 'keyValue': '={{ ' + day + '.toUTC().toISO() }}'},
        {'keyName': 'scheduled_at', 'condition': 'lt', 'keyValue': '={{ ' + day + '.plus({days: 1}).toUTC().toISO() }}'},
    ]
    if (guard.get('disabled') is True or guard.get('alwaysOutputData') is not True
            or params.get('resource') != 'row' or params.get('operation') != 'get'
            or params.get('dataTableId', {}).get('value') != 'IeU0DQdy1Qq33yxz'
            or params.get('matchType') != 'allConditions' or params.get('filters', {}).get('conditions') != filters
            or params.get('returnAll') is not False or params.get('limit') != 1):
        raise ValueError('Unexpected publication day guard')
    def check_if(name, expression):
        node = one(name, 'n8n-nodes-base.if')
        conditions = node.get('parameters', {}).get('conditions', {})
        expected = [{'leftValue': expression, 'rightValue': True, 'operator': {'type': 'boolean', 'operation': 'equals'}}]
        if node.get('disabled') is True or conditions.get('combinator') != 'and' or conditions.get('conditions') != expected:
            raise ValueError('Unexpected publication day condition')
    check_if('Дата свободна?', '={{ !$json.id }}')
    check_if('Занятая дата по расписанию?', "={{ $('Получить задачу по расписанию').isExecuted }}")
    skip = one('Отметить занятую дату', 'n8n-nodes-base.httpRequest').get('parameters', {})
    body = "={{ JSON.stringify({local_date:$('Получить задачу по расписанию').first().json.local_date,revision:$('Получить задачу по расписанию').first().json.revision}) }}"
    if accounts_graph:
        body = body.replace('}) }}', ",instagram_account_id:$('Получить задачу по расписанию').first().json.instagram_account_id}) }}")
        same_body = ['Отметить успешную постановку в очередь']
        if not multi:
            same_body.append('Подтвердить запуск по расписанию')
        for name in same_body:
            if one(name, 'n8n-nodes-base.httpRequest')['parameters'].get('jsonBody') != body:
                raise ValueError('Unexpected schedule destination')
    if (skip.get('authentication') != 'genericCredentialType' or skip.get('genericAuthType') != 'httpTemplatedCustomAuth'
            or skip.get('sendBody') is not True or skip.get('contentType') != 'json'
            or skip.get('specifyBody') != 'json' or skip.get('jsonBody') != body
            or skip.get('options', {}).get('timeout') != 10000
            or skip.get('options', {}).get('redirect', {}).get('redirect', {}).get('followRedirects') is not False):
        raise ValueError('Unexpected publication skip request')
    edge('План публикации', 0, 'Проверить дату в очереди')
    edge('Проверить дату в очереди', 0, 'Дата свободна?')
    if multi:
        schedule_node = "$('Получить задачу по расписанию')"
        binding = ("execution_id:$execution.id,instagram_account_id:$('План публикации').first().json.instagram_account_id,"
                   f"local_date:{schedule_node}.isExecuted ? {schedule_node}.first().json.local_date : null,"
                   f"revision:{schedule_node}.isExecuted ? {schedule_node}.first().json.revision : null")
        for name, suffix in (('Получить блокировку бюджета','budget-lock'),('Подтвердить запуск по расписанию','begin'),
                             ('Снять блокировку бюджета','budget-release'),('Подтвердить резерв бюджета','budget-release')):
            node = one(name, 'n8n-nodes-base.httpRequest')
            params = node.get('parameters', {})
            outcome = {'Снять блокировку бюджета':",outcome:'denied'",'Подтвердить резерв бюджета':",outcome:'reserved'"}.get(name,'')
            if (node.get('disabled') is True or params.get('method') != 'POST' or not params.get('sendBody')
                    or params.get('url') != 'https://3dprinta.shop/api/content-factory/schedule/' + suffix
                    or params.get('jsonBody') != '={{ JSON.stringify({' + binding + outcome + '}) }}'
                    or params.get('sendHeaders') is not True
                    or params.get('headerParameters', {}).get('parameters') != [{'name':'X-Content-Factory-Accounts','value':protocol}]
                    or node.get('credentials', {}).get('httpTemplatedCustomAuth', {}).get('id') != 'cfSchedClaimV01'):
                raise ValueError('Unexpected budget reservation guard')
        check_if('Блокировка бюджета получена?', '={{ $json.granted === true }}')
        check_if('Резерв бюджета подтверждён?', '={{ $json.released === true }}')
        edge('Дата свободна?', 0, 'Получить блокировку бюджета')
        edge('Получить блокировку бюджета', 0, 'Блокировка бюджета получена?')
        edge('Блокировка бюджета получена?', 0, 'Настройки бюджета')
        edge('Бюджет позволяет?', 0, 'Подтвердить запуск по расписанию')
        edge('Бюджет позволяет?', 1, 'Снять блокировку бюджета')
        edge('Снять блокировку бюджета', 0, 'Бюджет исчерпан')
        edge('Зарезервировать расход', 0, 'Подтвердить резерв бюджета')
        edge('Подтвердить резерв бюджета', 0, 'Резерв бюджета подтверждён?')
        edge('Резерв бюджета подтверждён?', 0, 'OpenAI — идея и текст')
    else:
        edge('Дата свободна?', 0, 'Настройки бюджета')
        edge('Бюджет позволяет?', 0, 'Запуск по расписанию?')
        edge('Запуск по расписанию?', 0, 'Подтвердить запуск по расписанию')
        edge('Запуск по расписанию?', 1, 'Зарезервировать расход')
    edge('Дата свободна?', 1, 'Занятая дата по расписанию?')
    edge('Занятая дата по расписанию?', 0, 'Отметить занятую дату')
    occupied_edges = workflow['connections'].get('Занятая дата по расписанию?', {}).get('main', [])
    if len(occupied_edges) > 2 or (len(occupied_edges) == 2 and occupied_edges[1]):
        raise ValueError('Unexpected manual publication branch')
    if workflow['connections'].get('Отметить занятую дату'):
        raise ValueError('Unexpected publication skip continuation')
    edge(gen, 0, 'Получить задачу по расписанию')
    edge('Получить задачу по расписанию', 0, 'Наступило время генерации?')
    edge('Наступило время генерации?', 0, 'Модели из кабинета')
    edge('Подтвердить запуск по расписанию', 0, 'Запуск получен?')
    edge('Запуск получен?', 0, 'Зарезервировать расход')
    edge('Идея в очереди — изображение', 0, 'Завершить запланированный запуск?')
    edge('Идея в очереди — видео', 0, 'Завершить запланированный запуск?')
    edge('Завершить запланированный запуск?', 0, 'Отметить успешную постановку в очередь')
    edge(pub, 0, 'Instagram — подготовить')
    edge('Instagram — подготовить', 0, 'Instagram — проверить и опубликовать')
    activate_edit(vault, workflow['activeVersionId'])


def provision_claim_credential(vault, n8n_api_key, credential_id, idempotency_key):
    """Send the dedicated token to a newly named n8n credential, once.

    The caller must use the existing dispatch fence and reconcile unknown
    outcomes before repeating. This function never returns the bearer.
    """
    import content_factory_n8n_write
    value = vault.read(CLAIM_TOKEN_SLOT)
    secret = value.get('token') if isinstance(value, dict) else None
    if not isinstance(secret, str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}', secret):
        raise ValueError('Schedule claim credential unavailable')
    return content_factory_n8n_write.bounded_provision('schedule', credential_id, n8n_api_key, secret, idempotency_key)


def _valid_time(value):
    return isinstance(value, str) and re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]', value) is not None


def _validate(record):
    if not isinstance(record, dict) or set(record) != {'revision', 'generation_time', 'publication_time'}:
        raise ValueError('Invalid schedule')
    if type(record['revision']) is not int or not 1 <= record['revision'] <= MAX_REVISION:
        raise ValueError('Invalid schedule revision')
    if not all(_valid_time(record[key]) for key in ('generation_time', 'publication_time')):
        raise ValueError('Invalid schedule time')
    return dict(record)


def read(vault):
    """Return None before initialization; invalid stored data fails closed."""
    record = vault.read(SLOT)
    return None if record is None else _validate(record)


def compare_and_save(vault, expected_revision, generation_time, publication_time):
    """Commit one complete revision, rejecting concurrent or stale edits."""
    if type(expected_revision) is not int or not 0 <= expected_revision < MAX_REVISION:
        raise ValueError('Invalid expected revision')
    candidate = _validate({'revision': expected_revision + 1,
                           'generation_time': generation_time,
                           'publication_time': publication_time})
    _require_reachable_schedule(generation_time, publication_time)
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        import content_factory_accounts as accounts
        if db.execute('SELECT 1 FROM vault WHERE provider=?', (accounts.SCHEDULES_SLOT,)).fetchone():
            raise accounts.AccountConflict('Use per-account schedules')
        row = db.execute('SELECT blob FROM vault WHERE provider=?', (SLOT,)).fetchone()
        current = 0
        if row:
            blob = bytes(row[0])
            saved = json.loads(vault.aead.decrypt(blob[:12], blob[12:], SLOT.encode()))
            current = _validate(saved)['revision']
        if current != expected_revision:
            raise ValueError('Schedule changed')
        nonce = secrets.token_bytes(12)
        payload = json.dumps(candidate, separators=(',', ':')).encode('utf-8')
        encrypted = nonce + vault.aead.encrypt(nonce, payload, SLOT.encode())
        db.execute('INSERT OR REPLACE INTO vault VALUES (?,?)', (SLOT, encrypted))
        db.commit()
    return candidate


def published_workflow_schedule(workflow):
    """Extract the existing schedule from the verified active factory.

    The caller must obtain this workflow over the fixed authenticated n8n API.
    Unrecognized or concurrently edited versions are rejected.
    """
    if (not isinstance(workflow, dict) or workflow.get('id') != FACTORY_ID
            or workflow.get('active') is not True or not workflow.get('activeVersionId')
            or workflow.get('activeVersionId') != workflow.get('versionId')
            or workflow.get('settings', {}).get('timezone') != 'Europe/Moscow'):
        raise ValueError('Unverified active workflow')
    nodes = workflow.get('nodes')
    if not isinstance(nodes, list): raise ValueError('Invalid workflow nodes')
    def one(name, kind):
        found = [n for n in nodes if isinstance(n, dict) and n.get('name') == name and n.get('type') == kind]
        if len(found) != 1 or found[0].get('disabled') is True: raise ValueError('Invalid workflow node')
        return found[0].get('parameters', {})
    trigger = one('Генерация — 10:00 МСК', 'n8n-nodes-base.scheduleTrigger')
    rules = trigger.get('rule', {}).get('interval')
    if not isinstance(rules, list) or len(rules) != 1 or not isinstance(rules[0], dict):
        raise ValueError('Invalid generation schedule')
    rule = rules[0]
    if rule.get('field', 'days') != 'days' or rule.get('daysInterval', 1) != 1:
        raise ValueError('Invalid generation schedule')
    hour, minute = rule.get('triggerAtHour'), rule.get('triggerAtMinute', 0)
    if type(hour) is not int or type(minute) is not int:
        raise ValueError('Invalid generation schedule')
    generation_time = f'{hour:02d}:{minute:02d}'
    plan = one('План публикации', 'n8n-nodes-base.set')
    assignments = plan.get('assignments', {}).get('assignments', [])
    if not isinstance(assignments, list): raise ValueError('Invalid publication schedule')
    if any(sum(isinstance(item, dict) and item.get('name') == name for item in assignments) != 1
           for name in ('scheduled_at', 'media_type')):
        raise ValueError('Invalid publication schedule')
    values = {item.get('name'): item.get('value') for item in assignments if isinstance(item, dict)}
    expected_scheduled = "={{ (() => { const now = $now.setZone('Europe/Moscow'); const noon = now.set({hour:12,minute:0,second:0,millisecond:0}); return (now < noon ? noon : noon.plus({days:1})).toISO(); })() }}"
    expected_media = "={{ (() => { const now = $now.setZone('Europe/Moscow'); const noon = now.set({hour:12,minute:0,second:0,millisecond:0}); return (now < noon ? noon : noon.plus({days:1})).weekday === 1 ? 'reel' : 'image'; })() }}"
    if values.get('scheduled_at') != expected_scheduled or values.get('media_type') != expected_media:
        raise ValueError('Unrecognized publication schedule')
    if not _valid_time(generation_time): raise ValueError('Invalid generation schedule')
    return {'generation_time': generation_time, 'publication_time': '12:00'}


def initialize_from_published_workflow(vault, workflow):
    settings = published_workflow_schedule(workflow)
    return compare_and_save(vault, 0, settings['generation_time'], settings['publication_time'])


def claim_due(vault, account_id, now, *, registry=False, account_aware=False):
    """Claim one target publication day and return its immutable settings.

    An already claimed day is never repeated after a timeout or restart. An
    operator must reconcile a claim whose downstream execution is uncertain.
    """
    if not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id):
        raise ValueError('Invalid account')
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Invalid current time')
    local = now.astimezone(ZoneInfo('Europe/Moscow'))
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        if registry:
            import content_factory_accounts as accounts
            if db.execute('SELECT 1 FROM vault WHERE provider=?', (accounts.SCHEDULES_SLOT,)).fetchone():
                raise accounts.AccountConflict('Upgrade scheduler')
            account_id = accounts.selected_account_id(vault, db=db)
            if not account_aware and account_id != accounts.LEGACY_ACCOUNT_ID:
                raise ValueError('Workflow cannot route to the selected account')
        _claims_table(db)
        condition, bindings = ("state='claimed'", ()) if registry else ("state='claimed' AND account_id=?", (account_id,))
        pending = db.execute('SELECT local_date,revision,scheduled_at,media_type,claimed_at,account_id '
                             'FROM content_factory_schedule_claims WHERE ' + condition +
                             ' ORDER BY local_date,claimed_at LIMIT 1', bindings).fetchone()
        if pending:
            account_id = pending[5]
            if registry and not account_aware and account_id != accounts.LEGACY_ACCOUNT_ID:
                raise ValueError('Workflow cannot resume the reserved account')
            claimed_at = datetime.fromisoformat(pending[4])
            if now >= datetime.fromisoformat(pending[2]):
                db.execute("UPDATE content_factory_schedule_claims SET state='missed',state_changed_at=? "
                           "WHERE account_id=? AND local_date=? AND state='claimed'",
                           (now.astimezone(timezone.utc).isoformat(), account_id, pending[0]))
                db.commit()
                return {'claimed': False}
            if timedelta(0) <= now.astimezone(timezone.utc) - claimed_at < timedelta(hours=24):
                db.commit()
                return {'claimed': True, 'local_date': pending[0], 'revision': pending[1],
                        'scheduled_at': pending[2], 'media_type': pending[3], 'resumed': True,
                        'instagram_account_id': account_id}
            raise ValueError('Unresolved schedule claim')
        row = db.execute('SELECT blob FROM vault WHERE provider=?', (SLOT,)).fetchone()
        if not row:
            raise ValueError('Schedule unavailable')
        blob = bytes(row[0])
        config = _validate(json.loads(vault.aead.decrypt(blob[:12], blob[12:], SLOT.encode())))
        gh, gm = map(int, config['generation_time'].split(':'))
        ph, pm = map(int, config['publication_time'].split(':'))
        generation = datetime.combine(local.date(), time(gh, gm), local.tzinfo)
        if local < generation:
            generation -= timedelta(days=1)
        if not generation <= local < generation + timedelta(minutes=5):
            db.commit()
            return {'claimed': False}
        target_date = generation.date() + timedelta(days=1 if (gh, gm) >= (ph, pm) else 0)
        if registry and db.execute('SELECT 1 FROM content_factory_schedule_claims WHERE local_date=? LIMIT 1',
                                   (target_date.isoformat(),)).fetchone():
            return {'claimed': False}
        target = datetime.combine(target_date, time(ph, pm), local.tzinfo)
        target_iso = target.isoformat()
        media_type = 'reel' if target_date.isoweekday() == 1 else 'image'
        state = 'missed' if local >= target else 'claimed'
        inserted = db.execute('INSERT OR IGNORE INTO content_factory_schedule_claims '
                              '(account_id,local_date,revision,scheduled_at,media_type,claimed_at,state,state_changed_at) '
                              'VALUES (?,?,?,?,?,?,?,?)',
                              (account_id, target_date.isoformat(), config['revision'], target_iso,
                               media_type, now.astimezone(timezone.utc).isoformat(), state,
                               now.astimezone(timezone.utc).isoformat())).rowcount
        db.commit()
        if not inserted or state == 'missed':
            return {'claimed': False}
        return {'claimed': True, 'local_date': target_date.isoformat(), 'revision': config['revision'],
                'scheduled_at': target_iso, 'media_type': media_type, 'resumed': False,
                'instagram_account_id': account_id}


def _claims_table(db):
    db.execute('CREATE TABLE IF NOT EXISTS content_factory_schedule_claims '
               '(account_id TEXT NOT NULL, local_date TEXT NOT NULL, '
               'revision INTEGER NOT NULL, scheduled_at TEXT NOT NULL, '
               'media_type TEXT NOT NULL, claimed_at TEXT NOT NULL, '
               'state TEXT NOT NULL, state_changed_at TEXT NOT NULL, '
               'PRIMARY KEY (account_id, local_date))')


def _multi_tables(db):
    _claims_table(db)
    db.execute('CREATE TABLE IF NOT EXISTS cf_schedule_dispatch '
               '(account_id TEXT NOT NULL, local_date TEXT NOT NULL, expires INTEGER NOT NULL, '
               'offered INTEGER, PRIMARY KEY(account_id,local_date))')
    db.execute('CREATE TABLE IF NOT EXISTS cf_budget_owners '
               '(execution_id TEXT PRIMARY KEY, account_id TEXT NOT NULL, local_date TEXT, revision INTEGER, '
               'phase TEXT NOT NULL, changed INTEGER NOT NULL)')
    db.execute("CREATE INDEX IF NOT EXISTS cf_budget_active ON cf_budget_owners(phase) WHERE phase IN ('reading','writing')")
    db.execute("CREATE INDEX IF NOT EXISTS cf_budget_denied ON cf_budget_owners(account_id,local_date,revision) WHERE phase='denied'")


def _instant(now):
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Timezone-aware time required')
    return now.astimezone(timezone.utc)


def claim_due_multi(vault, now, *, products=False):
    """Reserve every due account, then return one immutable job per worker.

    A new reservation may start up to a day after its intended publication
    time. Legacy claims retain their original deadline. A newly enabled
    schedule never backfills previous days when it is first polled.
    """
    import content_factory_accounts as accounts
    utc = _instant(now)
    local = utc.astimezone(ZoneInfo('Europe/Moscow'))
    stamp = int(utc.timestamp())
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        _multi_tables(db)
        settings = accounts.schedule_state(vault, db=db, products=products)
        if products:
            db.execute('CREATE TABLE IF NOT EXISTS cf_schedule_products '
                       '(account_id TEXT NOT NULL, local_date TEXT NOT NULL, product_key TEXT NOT NULL, '
                       'PRIMARY KEY(account_id,local_date))')
        timestamp = utc.isoformat()
        minute = local.strftime('%H:%M')
        for profile in settings['accounts']:
            if not profile['enabled'] or profile['generation_time'] != minute:
                continue
            target_day = local.date() + timedelta(days=int(profile['publication_time'] <= minute))
            if target_day.isoweekday() not in profile['days']:
                continue
            target = datetime.combine(target_day, time.fromisoformat(profile['publication_time']), local.tzinfo)
            key = (profile['instagram_account_id'], target_day.isoformat())
            reel_days = profile['reel_days'] if products else (1,)
            media = 'reel' if target_day.isoweekday() in reel_days else 'image'
            inserted = db.execute('INSERT OR IGNORE INTO content_factory_schedule_claims '
                                  '(account_id,local_date,revision,scheduled_at,media_type,claimed_at,state,state_changed_at) '
                                  "VALUES (?,?,?,?,?,?,'claimed',?)", (*key,settings['schedule_revision'],
                                  target.isoformat(),media,timestamp,timestamp)).rowcount
            if inserted:
                db.execute('INSERT INTO cf_schedule_dispatch(account_id,local_date,expires) VALUES (?,?,?)',
                           (*key,int(target.timestamp()) + 86400))
                if products:
                    db.execute('INSERT INTO cf_schedule_products(account_id,local_date,product_key) VALUES (?,?,?)',
                               (*key,profile['product_key']))
        # Materialize deadline metadata for outstanding legacy claims on first use.
        # SQLite converts their existing ISO timestamps including UTC offsets.
        db.execute('INSERT OR IGNORE INTO cf_schedule_dispatch(account_id,local_date,expires) '
                   "SELECT account_id,local_date,unixepoch(scheduled_at) FROM content_factory_schedule_claims WHERE state='claimed'")
        db.execute("UPDATE content_factory_schedule_claims SET state='missed',state_changed_at=? WHERE state='claimed' "
                   'AND (account_id,local_date) IN (SELECT account_id,local_date FROM cf_schedule_dispatch WHERE expires<=?)',
                   (timestamp,stamp))
        job = db.execute('SELECT c.account_id,c.local_date,c.revision,c.scheduled_at,c.media_type,d.offered '
                         'FROM content_factory_schedule_claims c JOIN cf_schedule_dispatch d USING(account_id,local_date) '
                         "WHERE c.state='claimed' ORDER BY d.offered IS NOT NULL,d.offered,c.scheduled_at,c.claimed_at,c.account_id LIMIT 1").fetchone()
        if job is not None:
            db.execute('UPDATE cf_schedule_dispatch SET offered=? WHERE account_id=? AND local_date=?',
                       (stamp,job[0],job[1]))
            if products:
                reserved = db.execute('SELECT product_key FROM cf_schedule_products WHERE account_id=? AND local_date=?',
                                      job[:2]).fetchone()
                product_key = reserved[0] if reserved is not None else accounts.LEGACY_PRODUCT_KEY
                if not accounts.valid_product_key(product_key):
                    raise ValueError('Invalid reserved product')
        db.commit()
    if job is None:
        return {'claimed': False}
    result = {'claimed': True, 'instagram_account_id': job[0], 'local_date': job[1], 'revision': job[2],
              'scheduled_at': job[3], 'media_type': job[4], 'resumed': job[5] is not None}
    if products:
        result['product_key'] = product_key
    return result


def _budget_inputs(execution_id, account_id, local_date, revision, now):
    if not isinstance(execution_id, str) or not re.fullmatch(r'[1-9][0-9]{0,31}',execution_id):
        raise ValueError('Invalid execution ID')
    if not isinstance(account_id, str) or not re.fullmatch(r'[1-9][0-9]{0,31}',account_id):
        raise ValueError('Invalid account ID')
    if local_date is not None or revision is not None:
        if (not isinstance(local_date, str) or not re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}',local_date)
                or type(revision) is not int or not 1 <= revision <= MAX_REVISION):
            raise ValueError('Invalid scheduled reservation')
    return _instant(now)


def _bindable(db, account_id, local_date, revision, stamp):
    return db.execute('SELECT 1 FROM content_factory_schedule_claims c '
                      'JOIN cf_schedule_dispatch d USING(account_id,local_date) '
                      "WHERE c.account_id=? AND c.local_date=? AND c.revision=? AND c.state='claimed' AND d.expires>?",
                      (account_id,local_date,revision,stamp)).fetchone() is not None


def acquire_budget(vault, execution_id, account_id, local_date, revision, now):
    """Fence the n8n read/check/reserve sequence across manual and timed jobs."""
    stamp = int(_budget_inputs(execution_id, account_id, local_date, revision, now).timestamp())
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        _multi_tables(db)
        db.execute("UPDATE cf_budget_owners SET phase='expired',changed=? WHERE phase='reading' AND changed<=?",
                   (stamp,stamp-120))
        binding = (account_id,local_date,revision)
        if local_date is None:
            import content_factory_accounts as accounts
            record = accounts._find(accounts._read(db, vault), account_id)
            allowed = record is not None and record['status'] == 'verified'
        else:
            allowed = _bindable(db, *binding, stamp)
        holder = db.execute('SELECT account_id,local_date,revision,phase FROM cf_budget_owners WHERE execution_id=?',
                            (execution_id,)).fetchone()
        if holder is not None:
            allowed = allowed and holder == (*binding,'reading')
        elif allowed:
            busy = db.execute("SELECT 1 FROM cf_budget_owners WHERE phase IN ('reading','writing') LIMIT 1").fetchone()
            allowed = busy is None
            if allowed:
                db.execute("INSERT INTO cf_budget_owners VALUES (?,?,?,?, 'reading',?)",
                           (execution_id,*binding,stamp))
        db.commit()
    return {'granted': allowed}


def begin_budget(vault, execution_id, account_id, local_date, revision, now):
    """Only the execution with a live read lease may reserve the cost once."""
    utc = _budget_inputs(execution_id, account_id, local_date, revision, now)
    stamp = int(utc.timestamp())
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        _multi_tables(db)
        if local_date is not None and not _bindable(db, account_id,local_date,revision,stamp):
            return {'begun':False}
        changed = db.execute("UPDATE cf_budget_owners SET phase='writing',changed=? WHERE execution_id=? AND account_id=? "
                             "AND local_date IS ? AND revision IS ? AND phase='reading' AND changed>?",
                             (stamp,execution_id,account_id,local_date,revision,stamp-120)).rowcount
        if changed and local_date is not None:
            db.execute("UPDATE content_factory_schedule_claims SET state='started',state_changed_at=? "
                       'WHERE account_id=? AND local_date=? AND revision=?', (utc.isoformat(),account_id,local_date,revision))
        db.commit()
    return {'begun':bool(changed)}


def release_budget(vault, execution_id, account_id, local_date, revision, now, *, outcome):
    utc = _budget_inputs(execution_id, account_id, local_date, revision, now)
    if outcome not in ('reserved','denied'):
        raise ValueError('Invalid budget outcome')
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        _multi_tables(db)
        row = db.execute('SELECT phase FROM cf_budget_owners WHERE execution_id=? AND account_id=? '
                         'AND local_date IS ? AND revision IS ?',(execution_id,account_id,local_date,revision)).fetchone()
        if row is None or row[0] not in (outcome,'writing' if outcome == 'reserved' else 'reading'):
            return {'released':False}
        if row[0] != outcome:
            db.execute('UPDATE cf_budget_owners SET phase=?,changed=? WHERE execution_id=?',
                       (outcome,int(utc.timestamp()),execution_id))
            if outcome == 'denied' and local_date is not None:
                # Previous releases understand 'missed'; the owner record retains the exact reason.
                db.execute("UPDATE content_factory_schedule_claims SET state='missed',state_changed_at=? "
                           "WHERE account_id=? AND local_date=? AND revision=? AND state='claimed'",
                           (utc.isoformat(),account_id,local_date,revision))
        db.commit()
    return {'released':True}


def begin_claim(vault, account_id, local_date, revision, now):
    """Allow one worker past the paid-generation boundary."""
    if not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id): raise ValueError('Invalid account')
    if not isinstance(local_date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', local_date): raise ValueError('Invalid date')
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION: raise ValueError('Invalid revision')
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None: raise ValueError('Invalid current time')
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        dispatch = db.execute("SELECT 1 FROM sqlite_master WHERE name='cf_schedule_dispatch' AND type='table'").fetchone()
        if dispatch and db.execute('SELECT 1 FROM cf_schedule_dispatch WHERE account_id=? AND local_date=?',
                                   (account_id, local_date)).fetchone():
            return {'begun': False}
        row = db.execute('SELECT scheduled_at FROM content_factory_schedule_claims '
                         "WHERE account_id=? AND local_date=? AND revision=? AND state='claimed'",
                         (account_id, local_date, revision)).fetchone()
        if row and now >= datetime.fromisoformat(row[0]):
            db.execute("UPDATE content_factory_schedule_claims SET state='missed',state_changed_at=? "
                       "WHERE account_id=? AND local_date=? AND revision=? AND state='claimed'",
                       (now.astimezone(timezone.utc).isoformat(), account_id, local_date, revision))
            db.commit()
            return {'begun': False}
        changed = db.execute("UPDATE content_factory_schedule_claims SET state='started',state_changed_at=? "
                             "WHERE account_id=? AND local_date=? AND revision=? AND state='claimed'",
                             (now.astimezone(timezone.utc).isoformat(), account_id, local_date, revision)).rowcount
        db.commit()
    return {'begun': changed == 1}


def finish_claim(vault, account_id, local_date, revision, now):
    """Record a finished generation after the queue entry was saved."""
    if not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id): raise ValueError('Invalid account')
    if not isinstance(local_date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', local_date): raise ValueError('Invalid date')
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION: raise ValueError('Invalid revision')
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None: raise ValueError('Invalid current time')
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state FROM content_factory_schedule_claims WHERE account_id=? AND local_date=? AND revision=?',
                         (account_id, local_date, revision)).fetchone()
        if row and row[0] == 'started':
            db.execute("UPDATE content_factory_schedule_claims SET state='completed',state_changed_at=? "
                       'WHERE account_id=? AND local_date=? AND revision=?',
                       (now.astimezone(timezone.utc).isoformat(), account_id, local_date, revision))
        db.commit()
    return {'finished': bool(row and row[0] in ('started', 'completed'))}


def skip_claim(vault, account_id, local_date, revision, now):
    """Stop before generation when a publication record already exists."""
    if not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id): raise ValueError('Invalid account')
    if not isinstance(local_date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', local_date): raise ValueError('Invalid date')
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION: raise ValueError('Invalid revision')
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None: raise ValueError('Invalid current time')
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        row = db.execute('SELECT state FROM content_factory_schedule_claims WHERE account_id=? AND local_date=? AND revision=?',
                         (account_id, local_date, revision)).fetchone()
        if row and row[0] in ('claimed', 'missed'):
            db.execute("UPDATE content_factory_schedule_claims SET state='skipped_existing',state_changed_at=? "
                       "WHERE account_id=? AND local_date=? AND revision=? AND state IN ('claimed','missed')",
                       (now.astimezone(timezone.utc).isoformat(), account_id, local_date, revision))
        db.commit()
    return {'skipped': bool(row and row[0] in ('claimed', 'missed', 'skipped_existing'))}


def _claim_status(row, now):
    state = row[3]
    if state == 'started' and now.astimezone(timezone.utc) - datetime.fromisoformat(row[4]) >= timedelta(minutes=30):
        state = 'needs_attention'
    deadline = datetime.fromtimestamp(row[6],timezone.utc) if row[6] is not None else datetime.fromisoformat(row[2])
    if state == 'claimed' and now >= deadline:
        state = 'missed'
    if state not in ('claimed', 'started', 'needs_attention', 'completed', 'missed', 'skipped_existing','budget_denied'): raise ValueError('Invalid claim state')
    return {'local_date': row[0], 'revision': row[1], 'scheduled_at': row[2], 'state': state,
            'state_changed_at': row[4], 'instagram_account_id':row[5]}


def claim_statuses(vault, account_id, now):
    if not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id): raise ValueError('Invalid account')
    return _statuses(vault, account_id, now)


def claim_statuses_all(vault, now):
    return _statuses(vault, None, now)


def _statuses(vault, account_id, now):
    utc = _instant(now)
    empty = {'latest': None, 'unresolved': []}
    with closing(sqlite3.connect(vault.path, timeout=5)) as db:
        db.execute('BEGIN')
        tables = {r[0] for r in db.execute("SELECT name FROM sqlite_master WHERE type='table' AND name IN "
                                           "('content_factory_schedule_claims','cf_schedule_dispatch','cf_budget_owners')")}
        if account_id is None:
            empty['budget_reconciliation'] = None
            if 'cf_budget_owners' in tables:
                held = db.execute('SELECT execution_id,account_id,local_date,revision,changed FROM cf_budget_owners '
                                  "WHERE phase='writing' AND changed<=? LIMIT 1", (int(utc.timestamp())-120,)).fetchone()
                if held:
                    empty['budget_reconciliation'] = {
                        'execution_id':held[0], 'instagram_account_id':held[1], 'local_date':held[2], 'revision':held[3],
                        'started_at':datetime.fromtimestamp(held[4],timezone.utc).isoformat()}
        if 'content_factory_schedule_claims' not in tables: return empty
        deadline = 'd.expires' if 'cf_schedule_dispatch' in tables else 'NULL'
        state = 'c.state'
        if 'cf_budget_owners' in tables:
            state = ("CASE WHEN c.state='missed' AND EXISTS (SELECT 1 FROM cf_budget_owners b "
                     "WHERE b.phase='denied' AND b.account_id=c.account_id AND b.local_date=c.local_date AND b.revision=c.revision) "
                     "THEN 'budget_denied' ELSE c.state END")
        query = ('SELECT c.local_date,c.revision,c.scheduled_at,' + state + ' AS display_state,c.state_changed_at,c.account_id,' + deadline +
                 ' FROM content_factory_schedule_claims c ')
        if 'cf_schedule_dispatch' in tables:
            query += 'LEFT JOIN cf_schedule_dispatch d USING(account_id,local_date) '
        query += 'WHERE c.account_id=? ' if account_id is not None else 'WHERE 1=1 '
        args = (account_id,) if account_id is not None else ()
        order = ' ORDER BY c.claimed_at DESC,c.account_id,c.local_date DESC '
        row = db.execute(query + order + 'LIMIT 1', args).fetchone()
        if row is None: return empty
        previous = db.execute(query + 'AND (c.account_id,c.local_date)<>(?,?) AND '
                              "(display_state='missed' OR (c.state='started' AND unixepoch(c.state_changed_at)<=?) "
                              "OR (c.state='claimed' AND coalesce(" + deadline + ',unixepoch(c.scheduled_at))<=?))' +
                              order + 'LIMIT 20', (*args,row[5],row[0],int(utc.timestamp())-1800,int(utc.timestamp()))).fetchall()
    return {**empty, 'latest': _claim_status(row, utc), 'unresolved': [_claim_status(item, utc) for item in previous]}


def latest_claim(vault, account_id, now):
    return claim_statuses(vault, account_id, now)['latest']
