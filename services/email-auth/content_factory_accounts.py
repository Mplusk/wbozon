"""Instagram destinations for this installation's existing Meta publishing credential.

Only the authenticated owner may edit the registry. Only the authenticated n8n
worker may lease a verification and attest its provider checks. These access
checks and the active workflow-version gate belong to the portal routes.
"""
import hashlib
import hmac
import re
import secrets
import sqlite3
import time
from contextlib import closing, contextmanager
from datetime import datetime, time as wall_time, timedelta
from zoneinfo import ZoneInfo

from content_factory_budget_vault import _decode, _seal


SLOT = 'content_factory_instagram_accounts'
SCHEDULES_SLOT = 'content_factory_instagram_schedules'
LEGACY_ACCOUNT_ID = '17841424373107722'
LEGACY_PRODUCT_KEY = 'ozon:300023'
LEASE_SECONDS = 300
MAX_REVISION = 2**53 - 1
MAX_ACCOUNTS = 100
_ID = re.compile(r'[1-9][0-9]{0,31}')
_USERNAME = re.compile(r'[a-zA-Z0-9._]{1,30}')
_PRODUCT_KEY = re.compile(r'[A-Za-z0-9:_-]{1,100}')
_NONCE = re.compile(r'[A-Za-z0-9_-]{43}')
_STATES = ('verified', 'pending', 'denied', 'error')


class AccountConflict(ValueError):
    """The owner must refresh the form before the requested change."""


def _valid(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _account(account_id, status, username=''):
    return {'instagram_account_id': account_id, 'status': status, 'username': username}


def _read(db, vault):
    row = db.execute('SELECT blob FROM vault WHERE provider=?', (SLOT,)).fetchone()
    if row is None:
        return {'revision': 0, 'selected_account_id': LEGACY_ACCOUNT_ID,
                'accounts': [_account(LEGACY_ACCOUNT_ID, 'verified', 'sidzenshop')]}
    state = _decode(vault, SLOT, row[0])
    if (not isinstance(state, dict) or set(state) != {'revision', 'selected_account_id', 'accounts'}
            or type(state['revision']) is not int or not 1 <= state['revision'] <= MAX_REVISION
            or not isinstance(state['accounts'], list) or not 1 <= len(state['accounts']) <= MAX_ACCOUNTS):
        raise ValueError('Invalid account registry')
    ids = set()
    for account in state['accounts']:
        if (not isinstance(account, dict) or set(account) not in (
                {'instagram_account_id', 'status', 'username'},
                {'instagram_account_id', 'status', 'username', 'lease'})
                or not _valid(_ID, account['instagram_account_id'])
                or account['instagram_account_id'] in ids or account['status'] not in _STATES
                or (account['status'] == 'verified' and not _valid(_USERNAME, account['username']))
                or (account['status'] != 'verified' and account['username'] != '')):
            raise ValueError('Invalid account record')
        ids.add(account['instagram_account_id'])
        if 'lease' in account:
            lease = account['lease']
            if (account['status'] != 'pending' or not isinstance(lease, dict)
                    or set(lease) != {'digest', 'expires'} or not _valid(re.compile('[0-9a-f]{64}'), lease['digest'])
                    or type(lease['expires']) is not int or lease['expires'] <= 0):
                raise ValueError('Invalid verification lease')
    chosen = _find(state, state['selected_account_id'])
    if chosen is None or chosen['status'] != 'verified':
        raise ValueError('Invalid account selection')
    return state


def _find(state, account_id):
    return next((account for account in state['accounts'] if account['instagram_account_id'] == account_id), None)


def _public(state):
    return {'revision': state['revision'], 'selected_account_id': state['selected_account_id'],
            'accounts': [_account(a['instagram_account_id'], a['status'], a['username']) for a in state['accounts']]}


def public_state(vault):
    with closing(sqlite3.connect(vault.path, timeout=2)) as db:
        return _public(_read(db, vault))


def selected_account_id(vault, *, db=None):
    """Optionally read inside the scheduler's transaction when reserving a new job."""
    if db is not None:
        return _read(db, vault)['selected_account_id']
    return public_state(vault)['selected_account_id']


def _slot(db, vault, name):
    row = db.execute('SELECT blob FROM vault WHERE provider=?', (name,)).fetchone()
    return _decode(vault, name, row[0]) if row is not None else None


def schedules_configured(vault):
    with closing(sqlite3.connect(vault.path, timeout=5)) as db:
        return db.execute('SELECT 1 FROM vault WHERE provider=?', (SCHEDULES_SLOT,)).fetchone() is not None


def valid_product_key(value):
    return _valid(_PRODUCT_KEY, value)


def products_configured(vault):
    with closing(sqlite3.connect(vault.path, timeout=5)) as db:
        saved = _slot(db, vault, SCHEDULES_SLOT)
        return saved is not None and 'version' in saved


def _weekdays(days):
    if (not isinstance(days, list) or len(days) > 7 or any(type(day) is not int or day not in range(1, 8) for day in days)
            or len(days) != len(set(days))):
        raise ValueError('Invalid publication days')
    return sorted(days)


def _rules(row):
    import content_factory_live_schedule as schedule
    if not isinstance(row, dict) or set(row) != {'enabled', 'generation_time', 'publication_time', 'days'}:
        raise ValueError('Invalid Instagram schedule')
    enabled, days = row['enabled'], _weekdays(row['days'])
    if (type(enabled) is not bool or (enabled and not days) or not schedule._valid_time(row['generation_time'])
            or not schedule._valid_time(row['publication_time'])):
        raise ValueError('Invalid Instagram schedule')
    return {**row, 'days': days}


def _product_rules(row):
    if (not isinstance(row, dict) or set(row) != {'enabled', 'generation_time', 'publication_time', 'product_key', 'photo_days', 'reel_days'}
            or not valid_product_key(row['product_key'])):
        raise ValueError('Invalid product schedule')
    photos, reels = _weekdays(row['photo_days']), _weekdays(row['reel_days'])
    _rules({key:row[key] for key in ('enabled', 'generation_time', 'publication_time')} | {'days':photos + reels})
    return {**row, 'photo_days':photos, 'reel_days':reels}


def _schedules(db, vault, state, *, products=False):
    import content_factory_live_schedule as schedule
    default = schedule._validate(_slot(db, vault, schedule.SLOT))
    saved = _slot(db, vault, SCHEDULES_SLOT)
    product_rules = isinstance(saved, dict) and 'version' in saved
    if saved is not None:
        if (not isinstance(saved, dict) or set(saved) != ({'revision', 'rules', 'version'} if product_rules else {'revision', 'rules'})
                or (product_rules and (type(saved['version']) is not int or saved['version'] != 3))
                or type(saved['revision']) is not int or not 1 <= saved['revision'] <= MAX_REVISION
                or not isinstance(saved['rules'], dict) or len(saved['rules']) > MAX_ACCOUNTS):
            raise ValueError('Invalid saved Instagram schedules')
        if product_rules and not products:
            raise AccountConflict('Upgrade scheduler to read product schedules')
        verified = {a['instagram_account_id'] for a in state['accounts'] if a['status'] == 'verified'}
        if saved['rules'].keys() - verified:
            raise ValueError('Unknown account in saved schedule')
    configured = saved['rules'] if saved is not None else {}
    result = _public(state)
    result['schedule_revision'] = saved['revision'] if saved is not None else default['revision']
    for account in result['accounts']:
        account_id = account['instagram_account_id']
        settings = configured.get(account_id)
        if account_id in configured and product_rules:
            account.update(_product_rules(settings))
            account['days'] = sorted(account['photo_days'] + account['reel_days'])
            continue
        if account_id in configured:
            account.update(_rules(settings))
        else:
            account.update(enabled=saved is None and account_id == state['selected_account_id'],
                           generation_time=default['generation_time'], publication_time=default['publication_time'],
                           days=list(range(1, 8)))
        if products:
            account.update(product_key=LEGACY_PRODUCT_KEY, photo_days=[day for day in account['days'] if day != 1],
                           reel_days=[1] if 1 in account['days'] else [])
    return result


def schedule_state(vault, *, db=None, products=False):
    if db is not None:
        return _schedules(db, vault, _read(db, vault), products=products)
    with closing(sqlite3.connect(vault.path, timeout=5)) as reader:
        reader.execute('BEGIN')
        return _schedules(reader, vault, _read(reader, vault), products=products)


def manual_product(vault, now):
    state = schedule_state(vault, products=True)
    account = _find(state, state['selected_account_id'])
    if not isinstance(now, datetime) or now.tzinfo is None or now.utcoffset() is None:
        raise ValueError('Timezone-aware time required')
    local = now.astimezone(ZoneInfo('Europe/Moscow'))
    result = {'instagram_account_id': account['instagram_account_id'], 'product_key': account['product_key'], 'manual_plan':None}
    for offset in range(8):
        day = local.date() + timedelta(days=offset)
        if day.isoweekday() not in account['days']:
            continue
        target = datetime.combine(day, wall_time.fromisoformat(account['publication_time']), local.tzinfo)
        if target > local:
            result['manual_plan'] = {'scheduled_at':target.isoformat(),
                                     'media_type':'reel' if day.isoweekday() in account['reel_days'] else 'image'}
            break
    return result


def save_schedules(vault, revision, schedule_revision, rows):
    """Replace the schedules for all verified profiles in one owner edit."""
    return _save_rules(vault, revision, schedule_revision, rows, products=False, allowed_product_keys=(), rights_confirmed=False)


def save_product_schedules(vault, revision, schedule_revision, rows, allowed_product_keys, *, rights_confirmed=False):
    return _save_rules(vault, revision, schedule_revision, rows, products=True,
                       allowed_product_keys=allowed_product_keys, rights_confirmed=rights_confirmed)


def _save_rules(vault, revision, schedule_revision, rows, *, products, allowed_product_keys, rights_confirmed):
    if not isinstance(rows, list) or len(rows) > MAX_ACCOUNTS:
        raise ValueError('Invalid schedule count')
    rules = {}
    for row in rows:
        account_id = row.get('instagram_account_id') if isinstance(row, dict) else None
        if not _valid(_ID, account_id) or account_id in rules:
            raise ValueError('Invalid or repeated Instagram ID')
        parse = _product_rules if products else _rules
        rules[account_id] = parse({key:value for key,value in row.items() if key != 'instagram_account_id'})
    with _transaction(vault) as (db, state):
        current = _schedules(db, vault, state, products=products)
        if (type(revision) is not int or type(schedule_revision) is not int or current['revision'] != revision
                or schedule_revision != current['schedule_revision']):
            raise AccountConflict('Account or schedule changed')
        if schedule_revision >= MAX_REVISION:
            raise ValueError('Schedule revision exhausted')
        verified = {a['instagram_account_id']: a for a in current['accounts'] if a['status'] == 'verified'}
        if set(rules) != set(verified):
            raise ValueError('Schedules must cover exactly the verified accounts')
        changed = [key for key,rule in rules.items() if any(verified[key][field] != v for field,v in rule.items())]
        if products:
            for key, rule in rules.items():
                new_product = rule['product_key'] != verified[key]['product_key']
                if ((new_product or (rule['enabled'] and key in changed))
                        and rule['product_key'] not in allowed_product_keys):
                    raise ValueError('Selected product unavailable')
                if new_product and rule['product_key'] != LEGACY_PRODUCT_KEY:
                    if rights_confirmed is not True:
                        raise ValueError('Owner confirmation of product rights required')
                    db.execute('CREATE TABLE IF NOT EXISTS cf_product_rights_audit '
                               '(account_id TEXT NOT NULL, product_key TEXT NOT NULL, revision INTEGER NOT NULL, at_utc INTEGER NOT NULL)')
                    db.execute('INSERT INTO cf_product_rights_audit(account_id,product_key,revision,at_utc) VALUES (?,?,?,?)',
                               (key,rule['product_key'],schedule_revision+1,int(time.time())))
        previous = _slot(db, vault, SCHEDULES_SLOT)
        if changed or previous is None or (products and 'version' not in previous):
            _write_schedules(db, vault, schedule_revision + 1, rules, products=products)
            for account_id in changed:
                _audit(db, account_id, 'schedule', int(time.time()))
        return _schedules(db, vault, state, products=products)


def _write_schedules(db, vault, revision, rules, *, products=False):
    if revision > MAX_REVISION:
        raise ValueError('Schedule revision exhausted')
    payload = {'revision': revision, 'rules': rules}
    if products:
        payload['version'] = 3
    db.execute('INSERT OR REPLACE INTO vault VALUES (?,?)', (SCHEDULES_SLOT, _seal(vault, SCHEDULES_SLOT, payload)))


@contextmanager
def _transaction(vault):
    with closing(sqlite3.connect(vault.path, timeout=5, isolation_level=None)) as db:
        db.execute('BEGIN IMMEDIATE')
        yield db, _read(db, vault)
        db.commit()


def _save(db, vault, state, *, visible_change=True):
    if visible_change:
        if state['revision'] >= MAX_REVISION:
            raise ValueError('Account registry revision exhausted')
        state['revision'] += 1
    db.execute('INSERT OR REPLACE INTO vault VALUES (?,?)', (SLOT, _seal(vault, SLOT, state)))


def _audit(db, account_id, event, timestamp):
    db.execute('CREATE TABLE IF NOT EXISTS content_factory_account_audit '
               '(id INTEGER PRIMARY KEY, account_id TEXT NOT NULL, event TEXT NOT NULL, at_utc INTEGER NOT NULL)')
    db.execute('INSERT INTO content_factory_account_audit(account_id,event,at_utc) VALUES (?,?,?)',
               (account_id, event, timestamp))


def _check_edit(account_id, revision, state):
    if not _valid(_ID, account_id) or type(revision) is not int or not 0 <= revision < MAX_REVISION:
        raise ValueError('Invalid account edit')
    if revision != state['revision']:
        raise AccountConflict('Account registry changed')


def add(vault, account_id, revision):
    with _transaction(vault) as (db, state):
        _check_edit(account_id, revision, state)
        account = _find(state, account_id)
        if account is None:
            if len(state['accounts']) >= MAX_ACCOUNTS:
                raise ValueError('Account limit reached')
            state['accounts'].append(_account(account_id, 'pending'))
        elif account['status'] in ('denied', 'error'):
            account['status'] = 'pending'
        else:
            return _public(state)
        _audit(db, account_id, 'request_verification', int(time.time()))
        _save(db, vault, state)
        return _public(state)


def select(vault, account_id, revision, *, manual_only=False):
    with _transaction(vault) as (db, state):
        _check_edit(account_id, revision, state)
        account = _find(state, account_id)
        if account is None or account['status'] != 'verified':
            raise ValueError('Select a verified account')
        if state['selected_account_id'] != account_id:
            if manual_only and _slot(db, vault, SCHEDULES_SLOT) is None:
                before = _schedules(db, vault, state)
                rules = {row['instagram_account_id']: {k:row[k] for k in ('enabled','days','generation_time','publication_time')}
                         for row in before['accounts'] if row['status'] == 'verified'}
                _write_schedules(db, vault, before['schedule_revision'] + 1, rules)
            state['selected_account_id'] = account_id
            _audit(db, account_id, 'select', int(time.time()))
            _save(db, vault, state)
        return _public(state)


def select_manual(vault, account_id, revision):
    return select(vault, account_id, revision, manual_only=True)


def remove(vault, account_id, revision):
    """Remove only from the registry of destinations for future jobs."""
    with _transaction(vault) as (db, state):
        _check_edit(account_id, revision, state)
        if state['selected_account_id'] == account_id:
            raise ValueError('Select another account first')
        account = _find(state, account_id)
        if account is not None:
            saved = _slot(db, vault, SCHEDULES_SLOT)
            if saved is not None:
                products = 'version' in saved
                schedules = _schedules(db, vault, state, products=products)
                if next(a for a in schedules['accounts'] if a['instagram_account_id'] == account_id)['enabled']:
                    raise ValueError('Disable the account schedule before removing it')
                if account_id in saved['rules']:
                    del saved['rules'][account_id]
                    _write_schedules(db, vault, saved['revision'] + 1, saved['rules'], products=products)
            state['accounts'].remove(account)
            _audit(db, account_id, 'remove', int(time.time()))
            _save(db, vault, state)
        return _public(state)


def challenge(vault, *, now=None):
    """Lease a single read-only check. No checks of other profiles are retried."""
    now = int(time.time()) if now is None else now
    with _transaction(vault) as (db, state):
        expired = False
        candidate = None
        for account in state['accounts']:
            if account['status'] != 'pending':
                continue
            if 'lease' not in account:
                if candidate is None:
                    candidate = account
            elif now >= account['lease']['expires']:
                account.pop('lease')
                account['status'] = 'error'
                _audit(db, account['instagram_account_id'], 'expired', now)
                expired = True
        if candidate is None:
            if expired:
                _save(db, vault, state)
            return {'pending': False}
        nonce = secrets.token_urlsafe(32)
        candidate['lease'] = {'digest': hashlib.sha256(nonce.encode('ascii')).hexdigest(),
                              'expires': now + LEASE_SECONDS}
        _save(db, vault, state, visible_change=expired)
        return {'pending': True, 'instagram_account_id': candidate['instagram_account_id'], 'nonce': nonce}


def complete(vault, account_id, nonce, status, username='', *, now=None):
    """Only accept a result for the leased ID, once, before its deadline."""
    if (not _valid(_ID, account_id) or not _valid(_NONCE, nonce) or status not in ('verified', 'denied', 'error')
            or (status == 'verified' and not _valid(_USERNAME, username))
            or (status != 'verified' and username != '')):
        raise ValueError('Invalid account verification result')
    now = int(time.time()) if now is None else now
    with _transaction(vault) as (db, state):
        account = _find(state, account_id)
        lease = account.get('lease') if account and account['status'] == 'pending' else None
        if not lease or not hmac.compare_digest(lease['digest'], hashlib.sha256(nonce.encode('ascii')).hexdigest()):
            return {'updated': False}
        accepted = now < lease['expires']
        account.pop('lease')
        account.update(status=status if accepted else 'error', username=username if accepted else '')
        _audit(db, account_id, account['status'] if accepted else 'expired', now)
        _save(db, vault, state)
        return {'updated': accepted}
