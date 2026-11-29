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
    cron = [{'field': 'cronExpression', 'expression': '*/5 * * * *'}]
    for name in ('Генерация — проверка каждые 5 минут', 'Публикация — проверка каждые 5 минут'):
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
        for name in ('Подтвердить запуск по расписанию', 'Отметить успешную постановку в очередь'):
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
    edge('Дата свободна?', 0, 'Настройки бюджета')
    edge('Дата свободна?', 1, 'Занятая дата по расписанию?')
    edge('Занятая дата по расписанию?', 0, 'Отметить занятую дату')
    occupied_edges = workflow['connections'].get('Занятая дата по расписанию?', {}).get('main', [])
    if len(occupied_edges) > 2 or (len(occupied_edges) == 2 and occupied_edges[1]):
        raise ValueError('Unexpected manual publication branch')
    if workflow['connections'].get('Отметить занятую дату'):
        raise ValueError('Unexpected publication skip continuation')
    edge('Генерация — проверка каждые 5 минут', 0, 'Получить задачу по расписанию')
    edge('Получить задачу по расписанию', 0, 'Наступило время генерации?')
    edge('Наступило время генерации?', 0, 'Модели из кабинета')
    edge('Бюджет позволяет?', 0, 'Запуск по расписанию?')
    edge('Запуск по расписанию?', 0, 'Подтвердить запуск по расписанию')
    edge('Запуск по расписанию?', 1, 'Зарезервировать расход')
    edge('Подтвердить запуск по расписанию', 0, 'Запуск получен?')
    edge('Запуск получен?', 0, 'Зарезервировать расход')
    edge('Идея в очереди — изображение', 0, 'Завершить запланированный запуск?')
    edge('Идея в очереди — видео', 0, 'Завершить запланированный запуск?')
    edge('Завершить запланированный запуск?', 0, 'Отметить успешную постановку в очередь')
    edge('Публикация — проверка каждые 5 минут', 0, 'Instagram — подготовить')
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
            account_id = accounts.selected_account_id(vault, db=db)
            if not account_aware and account_id != accounts.LEGACY_ACCOUNT_ID:
                raise ValueError('Workflow cannot route to the selected account')
        db.execute('CREATE TABLE IF NOT EXISTS content_factory_schedule_claims '
                   '(account_id TEXT NOT NULL, local_date TEXT NOT NULL, '
                   'revision INTEGER NOT NULL, scheduled_at TEXT NOT NULL, '
                   'media_type TEXT NOT NULL, claimed_at TEXT NOT NULL, '
                   'state TEXT NOT NULL, state_changed_at TEXT NOT NULL, '
                   'PRIMARY KEY (account_id, local_date))')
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


def begin_claim(vault, account_id, local_date, revision, now):
    """Allow one worker past the paid-generation boundary."""
    if not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id): raise ValueError('Invalid account')
    if not isinstance(local_date, str) or not re.fullmatch(r'\d{4}-\d{2}-\d{2}', local_date): raise ValueError('Invalid date')
    if type(revision) is not int or not 1 <= revision <= MAX_REVISION: raise ValueError('Invalid revision')
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None: raise ValueError('Invalid current time')
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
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
    if state == 'claimed' and now >= datetime.fromisoformat(row[2]):
        state = 'missed'
    if state not in ('claimed', 'started', 'needs_attention', 'completed', 'missed', 'skipped_existing'): raise ValueError('Invalid claim state')
    return {'local_date': row[0], 'revision': row[1], 'scheduled_at': row[2], 'state': state, 'state_changed_at': row[4]}


def claim_statuses(vault, account_id, now):
    if not isinstance(account_id, str) or not re.fullmatch(r'[0-9]{1,32}', account_id): raise ValueError('Invalid account')
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None: raise ValueError('Invalid current time')
    with closing(sqlite3.connect(vault.path, timeout=5)) as db:
        exists = db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='content_factory_schedule_claims'").fetchone()
        if not exists: return {'latest': None, 'unresolved': []}
        row = db.execute('SELECT local_date,revision,scheduled_at,state,state_changed_at FROM content_factory_schedule_claims '
                         'WHERE account_id=? ORDER BY claimed_at DESC LIMIT 1', (account_id,)).fetchone()
        if not row: return {'latest': None, 'unresolved': []}
        previous = db.execute('SELECT local_date,revision,scheduled_at,state,state_changed_at FROM content_factory_schedule_claims '
                              "WHERE account_id=? AND local_date<>? AND state IN ('started','missed','claimed') "
                              'ORDER BY claimed_at DESC LIMIT 100', (account_id, row[0])).fetchall()
    unresolved = [_claim_status(item, now) for item in previous]
    unresolved = [item for item in unresolved if item['state'] in ('needs_attention', 'missed')][:20]
    return {'latest': _claim_status(row, now), 'unresolved': unresolved}


def latest_claim(vault, account_id, now):
    return claim_statuses(vault, account_id, now)['latest']
