"""Persist the content-factory schedule in the portal's encrypted vault.

The caller must first connect and verify the n8n runtime. Saving a schedule
alone does not modify triggers or already queued publications.
"""
import json
import hmac
import re
import secrets
import sqlite3
from contextlib import closing
from datetime import datetime, time, timedelta, timezone
from zoneinfo import ZoneInfo

SLOT = 'content_factory_live_schedule'
CLAIM_TOKEN_SLOT = 'content_factory_schedule_claim_token'
MAX_REVISION = 2**53 - 1
FACTORY_ID = 'zWAbNcKhgzOX2PZq'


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


def claim_due(vault, account_id, now):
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
        db.execute('CREATE TABLE IF NOT EXISTS content_factory_schedule_claims '
                   '(account_id TEXT NOT NULL, local_date TEXT NOT NULL, '
                   'revision INTEGER NOT NULL, scheduled_at TEXT NOT NULL, '
                   'media_type TEXT NOT NULL, claimed_at TEXT NOT NULL, '
                   'state TEXT NOT NULL, state_changed_at TEXT NOT NULL, '
                   'PRIMARY KEY (account_id, local_date))')
        pending = db.execute('SELECT local_date,revision,scheduled_at,media_type,claimed_at '
                             'FROM content_factory_schedule_claims '
                             "WHERE account_id=? AND state='claimed' ORDER BY local_date LIMIT 1", (account_id,)).fetchone()
        if pending:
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
                        'scheduled_at': pending[2], 'media_type': pending[3], 'resumed': True}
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
                'scheduled_at': target_iso, 'media_type': media_type, 'resumed': False}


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


def _claim_status(row, now):
    state = row[3]
    if state == 'started' and now.astimezone(timezone.utc) - datetime.fromisoformat(row[4]) >= timedelta(minutes=30):
        state = 'needs_attention'
    if state == 'claimed' and now >= datetime.fromisoformat(row[2]):
        state = 'missed'
    if state not in ('claimed', 'started', 'needs_attention', 'completed', 'missed'): raise ValueError('Invalid claim state')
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
