"""Owner-confirmed seller operations. An interrupted transmission stays uncertain."""
from contextlib import closing, contextmanager, nullcontext
import hashlib
import hmac
import html
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import time
import urllib.error
from urllib.parse import parse_qs

import finance_gate
import market_catalog
import market_health
import market_transport
import ozon_review_reply
import external_keys
from ui import document


SCHEMA = (
    'CREATE TABLE IF NOT EXISTS control (id INTEGER PRIMARY KEY CHECK(id=1), paused INTEGER NOT NULL)',
    '''CREATE TABLE IF NOT EXISTS proposals (
        id TEXT PRIMARY KEY, key_id TEXT NOT NULL, request_id TEXT NOT NULL, operation TEXT NOT NULL,
        fingerprint TEXT NOT NULL, contract TEXT NOT NULL, slot TEXT NOT NULL, version TEXT NOT NULL,
        created INTEGER NOT NULL, expires INTEGER NOT NULL, status TEXT NOT NULL, body BLOB, result BLOB,
        UNIQUE(key_id,request_id))''',
    '''CREATE TABLE IF NOT EXISTS events (
        id INTEGER PRIMARY KEY, proposal TEXT, at INTEGER NOT NULL, event TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS ozon_review_replies (
        review_digest TEXT PRIMARY KEY, proposal TEXT NOT NULL)''',
    '''CREATE TABLE IF NOT EXISTS checked_price_proposals (
        proposal TEXT PRIMARY KEY, details BLOB NOT NULL)''',
)
REPLY_RESERVED = "('pending','unknown','accepted','reconciled_applied')"
STATUS = {'pending':'Ожидает подтверждения','expired':'Срок подтверждения истёк','rejected':'Отклонено владельцем',
          'unknown':'Требуется сверка результата на площадке','accepted':'Площадка подтвердила приём',
          'denied':'Площадка отклонила запрос','held':'Отправка остановлена до обращения к площадке',
          'reconciled_applied':'Владелец подтвердил выполнение на площадке',
          'reconciled_absent':'Владелец проверил отсутствие изменения на площадке'}

CHECKED_PRICE_ROUTES = frozenset((
    ('api-seller.ozon.ru','POST','/v1/product/import/prices'),
    ('api-seller.ozon.ru','POST','/v1/actions/products/update'),
    ('api-seller.ozon.ru','POST','/v2/actions/products/deactivate'),
    ('api-seller.ozon.ru','POST','/v1/product/action/timer/update'),
    ('api-seller.ozon.ru','POST','/v2/actions/auto-add/products/update'),
    ('api-seller.ozon.ru','POST','/v2/actions/auto-add/products/delete'),
    ('discounts-prices-api.wildberries.ru','POST','/api/v2/upload/task'),
    ('dp-calendar-api.wildberries.ru','POST','/api/v1/calendar/promotions/upload'),
))
CARD_ROUTES = frozenset(('/v2/product/pictures/import','/v1/product/pictures/import',
                         '/v1/product/attributes/update','/v3/product/import',
                         '/v1/product/import-by-sku','/v1/product/update/offer-id'))


def checked_price_route(row):
    return any((row.get('host'),row.get('method'),path) in CHECKED_PRICE_ROUTES
               for path in (row.get('path'),row.get('official_path')) if path)


def card_route(row):
    return row.get('market') == 'ozon' and row.get('method') == 'POST' and any(
        path in CARD_ROUTES for path in (row.get('path'),row.get('official_path')) if path)


def checked_contract(row, request):
    return _version([row,'checked_card_v1' if request.get('market')=='ozon_card' else 'checked_price_v1'])


class ActionError(ValueError):
    pass


def _json(obj):
    return json.dumps(obj,ensure_ascii=False,sort_keys=True,separators=(',',':'),allow_nan=False)


def _version(row):
    return hashlib.sha256(_json(row).encode()).hexdigest()


def _contract_version(row):
    if ozon_review_reply.is_reply_route(row):
        # A release without the mandatory precheck must reject this approval.
        return _version([row,'ozon_review_content_and_comment_precheck_v2'])
    return _version(row)


def fingerprint(operation, inputs):
    return _version(market_catalog.normalized(market_catalog.routes()[operation],inputs))


@contextmanager
def exclusive(path):
    fd=os.open(path,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
    with os.fdopen(fd,'r+b') as handle:
        if os.name=='nt':
            import msvcrt
            msvcrt.locking(handle.fileno(),msvcrt.LK_LOCK,1)
        else:
            import fcntl
            fcntl.flock(handle,fcntl.LOCK_EX)
        yield


@contextmanager
def transmission(dispatch, arguments):
    """The sending process must own this fence even if its WSGI parent dies."""
    if not isinstance(dispatch,dict):
        raise finance_gate.LocalPreparationError('Missing approval')
    path,pid=dispatch['journal'],dispatch['proposal']
    with exclusive(path+'.wire.lock'):
        uri=Path(path).resolve().as_uri()+'?mode=rw'
        with closing(sqlite3.connect(uri,uri=True,timeout=1)) as db, db:
            db.execute('BEGIN IMMEDIATE')
            row=db.execute("SELECT status,operation,fingerprint FROM proposals WHERE id=?",(pid,)).fetchone()
            current=db.execute('SELECT paused FROM control WHERE id=1').fetchone()
            approval=db.execute("SELECT max(id) FROM events WHERE proposal=? AND event='owner_approved'",(pid,)).fetchone()[0]
            stop=db.execute("SELECT coalesce(max(id),0) FROM events WHERE event='paused'").fetchone()[0]
            sent=db.execute("SELECT 1 FROM events WHERE proposal=? AND event='wire_started'",(pid,)).fetchone()
            if (not row or row!=('unknown',arguments['operation_id'],fingerprint(arguments['operation_id'],arguments['input']))
                    or current!=(0,) or not approval or approval<=stop or sent):
                raise finance_gate.LocalPreparationError('Approval is no longer available')
            review_key=db.execute("SELECT key_id FROM proposals WHERE id=?",(pid,)).fetchone()[0].startswith('rv_')
            if review_key and arguments['operation_id']!=ozon_review_reply.OPERATION:
                raise finance_gate.LocalPreparationError('Invalid review approval')
            db.execute("INSERT INTO events(proposal,at,event) VALUES(?,strftime('%s','now'),'wire_started')",(pid,))
        yield review_key


class Store:
    def __init__(self, portal, *, subject=None):
        self.portal = portal
        self.subject = subject
        self.path = str(portal.vault.path)+'.market-actions'
        fd = os.open(self.path,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
        os.close(fd)
        with self.db() as db:
            for ddl in SCHEMA:
                db.execute(ddl)
            db.execute('INSERT OR IGNORE INTO control VALUES(1,0)')

    @contextmanager
    def db(self):
        with closing(sqlite3.connect(self.path,timeout=2)) as db:
            db.row_factory = sqlite3.Row
            with db:
                yield db

    def now(self):
        return int(self.portal.login.clock())

    def event(self,db,pid,event):
        db.execute('INSERT INTO events(proposal,at,event) VALUES(?,?,?)',(pid,self.now(),event))

    def require_client(self, db, pid):
        # A browser owner needs the full journal. An external client may only
        # read its own proposals, even when two OAuth clients share one key.
        if self.subject is not None and not db.execute(
                'SELECT 1 FROM events WHERE proposal=? AND event=?',
                (pid, 'mcp_client:' + self.subject)).fetchone():
            raise ActionError('Заявка недоступна этому приложению. Проверьте её в кабинете.')

    def encrypt(self,pid,kind,obj):
        nonce=secrets.token_bytes(12)
        return nonce+self.portal.vault.aead.encrypt(nonce,_json(obj).encode(),(pid+':'+kind).encode())

    def decrypt(self,pid,kind,blob):
        return json.loads(self.portal.vault.aead.decrypt(blob[:12],blob[12:],(pid+':'+kind).encode()))

    def account(self,row):
        if row['host']==market_catalog.DIGITAL_HOST:
            snapshot=self.portal.vault.snapshot('wb_digital')
            if not snapshot:
                raise ActionError('Для этой операции нужен отдельный токен WB Цифровой.')
            return 'wb_digital',snapshot[0],snapshot[1]
        provider=row['market']
        slots=[provider+'_write']
        preferred=market_catalog.category_key(row['host']) if provider=='wb' else None
        for slot in [*slots,preferred,provider]:
            if slot and (snapshot:=self.portal.vault.snapshot(slot)):
                return slot,snapshot[0],snapshot[1]
        raise ActionError('Ключ площадки для этого действия ещё не настроен.')

    def cleanup(self,db):
        db.execute("UPDATE proposals SET status='expired',body=NULL WHERE status='pending' AND expires<=?",(self.now(),))
        db.execute("UPDATE proposals SET body=NULL,result=NULL WHERE created<? AND status NOT IN ('unknown','pending')",
                   (self.now()-30*86400,))
        db.execute("DELETE FROM checked_price_proposals WHERE proposal IN (SELECT id FROM proposals WHERE status IN ('expired','rejected') OR (created<? AND status NOT IN ('unknown','pending')))",
                   (self.now()-30*86400,))

    def reply_reservation(self,db,review_id,exclude=''):
        row=db.execute(
            'SELECT p.* FROM ozon_review_replies r JOIN proposals p ON p.id=r.proposal '
            'WHERE r.review_digest=? AND p.id<>? AND p.status IN '+REPLY_RESERVED,
            (_version(review_id),exclude)).fetchone()
        if row:
            return row
        # Preserve outstanding generic requests created before the review fence.
        for row in db.execute(
            'SELECT * FROM proposals WHERE operation=? AND id<>? AND body IS NOT NULL '
            'AND id NOT IN (SELECT proposal FROM ozon_review_replies) AND status IN '+REPLY_RESERVED,
            (ozon_review_reply.OPERATION,exclude)):
            if self.decrypt(row['id'],'input',row['body'])['body'].get('review_id')==review_id:
                return row
        return None

    def propose_review_reply(self,key,args):
        market_catalog.validate(ozon_review_reply.TOOL,args)
        return self.propose(key,{'operation_id':ozon_review_reply.OPERATION,
                                 'input':{'body':dict(args,mark_review_as_processed=False)},
                                 'request_id':secrets.token_urlsafe(20)})

    def review_reply(self,key,args):
        """A scoped preview is never an approval. Only the digest is journalled."""
        market_catalog.validate(ozon_review_reply.CONFIRM_TOOL,args)
        if not self.subject or not key.startswith('rv_') or not self.portal.external_keys.active(key):
            raise ActionError('Нужен отдельный ключ «Отзывы Ozon».')
        operation=ozon_review_reply.OPERATION
        slot,creds,version=self.account(market_catalog.routes()[operation])
        body=dict(review_id=args['review_id'],text=args['text'],
                  mark_review_as_processed=args.get('mark_review_as_processed',False))
        token=args.get('confirm_token')
        nonce=secrets.token_urlsafe(32) if token is None else token
        digest='rv_'+_version([key,self.subject,slot,version,body,nonce])
        if token is None:
            params={'review_id':body['review_id']}
            try:
                if self.portal.gateway is self.portal.native_provider:
                    data=self.portal.native_provider('ozon_review_info',params,creds,self.portal.finance_gate_dir)
                else:
                    data=self.portal.gateway('ozon_review_info',params,creds)
            except ozon_review_reply.READ_ERRORS as error:
                info=ozon_review_reply.error_metadata(error)
                return dict(status='action_unavailable',reason=ozon_review_reply.HTTP_REASON.get(
                    info.get('http_status'),'review_check_unavailable'),**info)
            if not data.get('items') or data['items'][0].get('review_id')!=body['review_id']:
                return dict(status='action_unavailable',reason=data.get('status','review_check_unavailable'),
                            http_status=data.get('http_status'),retry_after_seconds=data.get('retry_after_seconds'))
            review=data['items'][0]
            preview=dict(body,review=review,untrusted_data=True,
                         product={k:review.get(k) for k in ('sku','sku_exact','offer_id')},
                         existing_reply=review.get('seller_reply'),publication_status='not_sent')
            if review.get('can_reply') is not True:
                return dict(preview,status='action_unavailable',reason=review.get('cannot_reply_reason'),
                            **{k:review[k] for k in ('http_status','retry_after_seconds','chat_status') if k in review})
            queued=self.propose(key,{'operation_id':operation,'input':{'body':body},'request_id':digest},
                                review_account=(slot,version))
            return dict(preview,status='preview',confirm_token=nonce,proposal_id=queued['proposal_id'],
                        expires_at=queued['expires_at'],requires_user_confirmation=True)

        # A parallel confirmation can only observe the first result. Never send it again.
        with exclusive(self.path+'.review-confirm.lock'):
            with self.db() as db:
                self.cleanup(db)
                p=db.execute('SELECT * FROM proposals WHERE key_id=? AND request_id=?',(key,digest)).fetchone()
                if not p or p['operation']!=operation or p['status'] not in ('pending','accepted','unknown'):
                    return dict(status='action_unavailable',reason='invalid_or_expired_confirmation')
                self.require_client(db,p['id'])
                pid=p['id']
            if p['status']=='pending':
                self._decision(pid,'approve',{'confirm':'yes','fingerprint':fingerprint(operation,{'body':body})},
                               review_digest=digest)
            else:
                self.refresh_review(p,creds,body)
            receipt=self.status(key,pid)
            outcome=receipt.pop('outcome',{})
            outcome.setdefault('review_id',body['review_id'])
            outcome.setdefault('comment_id',None)
            outcome.setdefault('publication_confirmed',False)
            outcome.setdefault('publication_status','unknown' if receipt['status']=='unknown' else 'not_sent')
            return dict(receipt,**outcome,confirmation_reused=p['status']!='pending')

    def refresh_review(self,p,creds,body):
        previous=self.decrypt(p['id'],'result',p['result']) if p['result'] else {}
        if previous.get('publication_status') in ('published','rejected'):
            return
        deadline=time.monotonic()+12
        def comments(method,url,*,body):
            if time.monotonic()>=deadline:
                raise TimeoutError()
            params={k:body[k] for k in ('review_id','limit','offset')}
            if self.portal.gateway is self.portal.native_provider:
                page=self.portal.native_provider('ozon_review_comments',params,creds,self.portal.finance_gate_dir,
                                                 report_deadline=deadline)
            else:
                page=self.portal.gateway('ozon_review_comments',params,creds)
            if page.get('status') not in (None,'ready','ok'):
                raise ValueError('Comments unavailable')
            return {'comments':page.get('items')}
        result=ozon_review_reply.verify(comments,body['review_id'],body['text'],previous.get('comment_id'))
        if not result['comment_verified']:
            return
        with self.db() as db:
            changed=db.execute('UPDATE proposals SET result=?,status=? WHERE id=? AND status=?',
                (self.encrypt(p['id'],'result',result),'accepted',p['id'],p['status']))
            if changed.rowcount:
                self.event(db,p['id'],'comment_verified')

    def propose(self,key,args,*,checked=None,review_account=None):
        scoped=review_account is not None
        market_catalog.validate('market_api_propose',args,confirmed_review=scoped)
        card_checked = bool(checked and checked['request'].get('market')=='ozon_card')
        price_scoped = bool(checked and checked['request'].get('market')=='ozon' and key.startswith('op_'))
        content_scoped = bool(card_checked and key.startswith('oc_'))
        allowed_key = key.startswith('rv_' if scoped else 'cp_') or price_scoped or content_scoped
        if ((price_scoped or content_scoped) and not external_keys.ozon_development_write_enabled()
                or not allowed_key or not self.portal.external_keys.active(key)
                or scoped and args['operation_id']!=ozon_review_reply.OPERATION):
            raise ActionError('Для регистрации запроса нужен ключ с правом предложений.')
        row=market_catalog.routes()[args['operation_id']]
        if card_route(row) and not card_checked:
            raise ActionError('Для изменения карточки нужен отдельный проверенный предпросмотр.')
        if card_checked and (not content_scoped or not card_route(row)):
            raise ActionError('Для карточки нужен отдельный ключ с правом работы с содержимым.')
        if checked_price_route(row) and checked is None:
            raise ActionError('Для цен и участия в акции используйте market_price_promo_propose с проверкой площадки.')
        identity=fingerprint(row['operation_id'],args['input'])
        review_id=args['input']['body']['review_id'] if ozon_review_reply.is_reply_route(row) else None
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            self.cleanup(db)
            old=db.execute('SELECT * FROM proposals WHERE key_id=? AND request_id=?',(key,args['request_id'])).fetchone()
            if old:
                self.require_client(db,old['id'])
                if old['fingerprint']!=identity:
                    raise ActionError('Этот request_id уже использован для других параметров.')
                previous=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(old['id'],)).fetchone()
                if bool(previous) != bool(checked):
                    raise ActionError('Этот request_id уже использован для другого вида заявки.')
                if previous and self.decrypt(old['id'],'checked-price',previous[0])['request'] != checked['request']:
                    raise ActionError('Этот request_id уже использован с другими условиями.')
                return self.receipt(old)
            if db.execute('SELECT paused FROM control WHERE id=1').fetchone()[0]:
                raise ActionError('Владелец остановил запись.')
            if review_id is not None and (previous:=self.reply_reservation(db,review_id)):
                if scoped and previous['key_id']==key and previous['status']=='pending':
                    self.require_client(db,previous['id'])
                    db.execute("UPDATE proposals SET status='rejected',body=NULL WHERE id=?",(previous['id'],))
                    self.event(db,previous['id'],'preview_replaced')
                elif not scoped and previous['key_id']==key and previous['fingerprint']==identity:
                    self.require_client(db,previous['id'])
                    return self.receipt(previous)
                else:
                    raise ActionError('По этому отзыву уже есть заявка, ответ или результат, требующий сверки.')
            if db.execute("SELECT 1 FROM proposals WHERE fingerprint=? AND status IN ('pending','unknown')",(identity,)).fetchone():
                raise ActionError('Такое действие уже ожидает подтверждения или сверки.')
            if db.execute('SELECT COUNT(*) FROM proposals WHERE created>?',(self.now()-3600,)).fetchone()[0]>=30:
                raise ActionError('Достигнут часовой лимит предложений.')
            slot,account,version=self.account(row)
            if checked and (slot != checked['slot'] or version != checked['version']):
                raise ActionError('Ключ площадки изменился во время проверки. Повторите подготовку.')
            if scoped and review_account!=(slot,version):
                raise ActionError('Ключ площадки изменился. Повторите предпросмотр.')
            market_catalog.build_request(row,args['input'],account,confirmed_review=scoped)
            retained=db.execute('SELECT coalesce(sum(coalesce(length(body),0)+coalesce(length(result),0)),0) FROM proposals').fetchone()[0]
            retained+=db.execute('SELECT coalesce(sum(length(details)),0) FROM checked_price_proposals').fetchone()[0]
            checked_size=len(_json(checked['preview']).encode()) if checked else 0
            if checked_size>65536 or retained+len(_json(args['input']).encode())+checked_size>32*1024*1024:
                raise ActionError('Хранилище ожидающих операций заполнено.')
            pid=secrets.token_hex(16)
            db.execute('INSERT INTO proposals VALUES(?,?,?,?,?,?,?,?,?,?,?,?,NULL)',
                       (pid,key,args['request_id'],row['operation_id'],identity,
                        checked_contract(row,checked['request']) if checked else _contract_version(row),slot,version,
                        self.now(),self.now()+900,'pending',self.encrypt(pid,'input',args['input'])))
            if checked:
                db.execute('INSERT INTO checked_price_proposals VALUES (?,?)',
                           (pid,self.encrypt(pid,'checked-price',{'request':checked['request'],'preview':checked['preview']})))
            if review_id is not None:
                db.execute('INSERT OR REPLACE INTO ozon_review_replies VALUES(?,?)',(_version(review_id),pid))
            self.event(db,pid,'proposed')
            if self.subject is not None:
                self.event(db,pid,'mcp_client:'+self.subject)
            return self.receipt(db.execute('SELECT * FROM proposals WHERE id=?',(pid,)).fetchone())

    def checked_read(self,creds,deadline=None):
        deadline=min(time.monotonic()+15,deadline) if deadline is not None else time.monotonic()+15
        def read(operation_id,inputs):
            args={'operation_id':operation_id,'input':inputs}
            market_catalog.validate('market_api_read',args)
            for attempt in range(3):
                if time.monotonic() >= deadline:
                    raise ActionError('Проверка площадки заняла слишком много времени.')
                try:
                    if self.portal.gateway is self.portal.native_provider:
                        return self.portal.native_provider('market_api_read',args,creds,self.portal.finance_gate_dir,
                                                           report_deadline=deadline)
                    return self.portal.gateway('market_api_read',args,creds)
                except finance_gate.GateError as error:
                    delay=error.retry_after_seconds if error.reason in ('busy','cooldown') else None
                    if type(delay) is not int or delay < 0 or attempt==2 or delay+.05>=deadline-time.monotonic():
                        raise
                except urllib.error.HTTPError as error:
                    delay=getattr(error,'retry_after_seconds',None) if error.code==429 else None
                    if type(delay) is not int or delay < 0 or attempt==2 or delay+.05>=deadline-time.monotonic():
                        raise
                    error.close()
                time.sleep(delay+.05)
        return read

    def propose_checked(self,key,args,*,deadline=None):
        import price_promo_ozon
        import price_promo_wb
        scoped=key.startswith('op_') and external_keys.ozon_development_write_enabled()
        if (not (key.startswith('cp_') or scoped) or not self.portal.external_keys.active(key)
                or scoped and args['market']!='ozon'):
            raise ActionError('Для заявки нужен активный ключ с правом предложений.')
        market=args['market']
        module=price_promo_ozon if market=='ozon' else price_promo_wb
        request={'market':market,'action':args['action'],'input':args['input']}
        with self.db() as db:
            self.cleanup(db)
            old=db.execute('SELECT * FROM proposals WHERE key_id=? AND request_id=?',(key,args['request_id'])).fetchone()
            if old:
                self.require_client(db,old['id'])
                previous=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(old['id'],)).fetchone()
                if not previous:
                    raise ActionError('Этот request_id уже использован для другого вида заявки.')
                details=self.decrypt(old['id'],'checked-price',previous[0])
                if details['request']!=request:
                    raise ActionError('Этот request_id уже использован с другими условиями.')
                receipt=self.receipt(old)
                receipt['preview']=details['preview']
                receipt['approval_url']=self.portal.login.origin+'/settings/catalog#proposal-'+old['id']
                return receipt
        # Select credentials for the same provider account as the eventual write.
        reference=('ozon_prices_update' if market=='ozon' else
                   'wb_post_api_calendar_promotions_upload' if args['action']=='add_promotion' else 'wb_prices_set')
        row=market_catalog.routes().get(reference)
        if row is None:
            raise ActionError('Маршрут площадки недоступен.')
        slot,creds,version=self.account(row)
        if market=='wb' and not market_transport._wb_personal(creds.get('api_token','')):
            raise ActionError('Для проверяемых цен и акций WB нужен персональный или сервисный токен: интервалы базового токена не позволяют проверить данные и отправить запрос до истечения заявки.')
        try:
            read=self.checked_read(creds,deadline)
            preview=module.verified_preview(read,action=args['action'],
                **args['input'],**({'require_identity':True,'allow_threshold_removal':True,'allow_timer':True,
                                    'allow_auto_schedule':True} if scoped else {}))
            if scoped:
                self.card_permission(creds,preview['operation_id'],read=read)
        except Exception:
            raise ActionError('Не удалось проверить актуальные условия площадки. Заявка не создана.') from None
        result=self.propose(key,{'operation_id':preview['operation_id'],'input':preview['input'],
                                 'request_id':args['request_id']},
                            checked={'slot':slot,'version':version,'request':request,'preview':preview})
        with self.db() as db:
            stored=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(result['proposal_id'],)).fetchone()
        if not stored:
            raise ActionError('Защищённые условия заявки недоступны.')
        result['preview']=self.decrypt(result['proposal_id'],'checked-price',stored[0])['preview']
        result['approval_url']=self.portal.login.origin+'/settings/catalog#proposal-'+result['proposal_id']
        return result

    def card_reader(self,creds):
        read=self.checked_read(creds)
        def call(name,args):
            if name=='market_api_read':
                return read(args['operation_id'],args['input'])
            if name=='ozon_sku_daily':
                return self.portal.read_gateway(name,args,creds,report_subject=self.subject)
            if name not in ('ozon_card_snapshot','ozon_card_history'):
                raise ActionError('Неподдерживаемое чтение карточки.')
            if self.portal.gateway is self.portal.native_provider:
                return self.portal.native_provider(name,args,creds,self.portal.finance_gate_dir)
            return self.portal.gateway(name,args,creds)
        return call

    def card_experiment(self,key,args,operation):
        import ozon_experiments
        if (not key.startswith('oc_') or not self.portal.external_keys.active(key)
                or not external_keys.ozon_development_write_enabled()):
            raise ActionError('Нужен включённый отдельный ключ для карточек Ozon.')
        _,creds,_=self.account(market_catalog.routes()['ozon_update_characteristics'])
        try:
            if operation=='create':
                with exclusive(self.path+'.experiments.lock'):
                    return ozon_experiments.create(self.card_reader(creds),self,key,args,creds)
            return ozon_experiments.measure(self.card_reader(creds),self,key,args['experiment_id'],creds)
        except ValueError:
            raise ActionError('План или данные эксперимента не прошли проверку.') from None

    def propose_price_batch(self,key,args):
        import price_promo_ozon
        if (not key.startswith('op_') or not self.subject or not self.portal.external_keys.active(key)
                or not external_keys.ozon_development_write_enabled()):
            raise ActionError('Нужен включённый отдельный ключ для цен Ozon.')
        products=set()
        for item in args['items']:
            preview=price_promo_ozon.preview_price_change(**item)
            product=preview['input']['body']['prices'][0]['product_id']
            if product in products:
                raise ActionError('Товар повторяется в списке.')
            products.add(product)
        batch='price_batch:'+_version([key,self.subject,args['request_id']])+':'
        payload=_version(args['items'])
        with self.db() as db:
            db.execute('BEGIN IMMEDIATE')
            existing=db.execute('SELECT event FROM events WHERE proposal IS NULL AND event LIKE ?',(batch+'%',)).fetchall()
            if any(row['event']!=batch+payload for row in existing):
                raise ActionError('Этот request_id уже использован для другого состава.')
            if not existing:
                self.event(db,None,batch+payload)
        results=[]
        deadline=time.monotonic()+20
        for item in args['items']:
            if time.monotonic()>=deadline:
                results.append({'product_id':item['product_id'],'status':'not_attempted',
                                'reason':'batch_time_budget_exhausted'})
                continue
            request_id='price_'+_version([key,self.subject,args['request_id'],item['product_id']])
            try:
                result=self.propose_checked(key,{'market':'ozon','action':'set_seller_price',
                                                 'input':item,'request_id':request_id},deadline=deadline)
                results.append({'product_id':item['product_id'],**result})
            except (ActionError,ValueError):
                results.append({'product_id':item['product_id'],'status':'action_unavailable',
                                'reason':'product_preview_unavailable'})
        pending=any(x['status']=='pending' for x in results)
        return {'status':'preview' if all(x['status']=='pending' for x in results) else
                         'already_processed' if all(x['status'] in ('accepted','unknown','denied','held') for x in results)
                         else 'partial',
                'items':results,'requires_user_confirmation':pending,
                'confirmation_scope':'each_proposal','publication_status':'not_sent'}

    def card_permission(self,creds,operation,*,read=None):
        response=(read or self.checked_read(creds))('ozon_post_v1_roles',{})
        roles=response.get('data',{}).get('roles')
        route=market_catalog.routes()[operation]
        if (response.get('http_status')!=200 or not isinstance(roles,list) or
                not all(isinstance(r,dict) and isinstance(r.get('methods'),list) for r in roles) or
                not any(route['path'] in r['methods'] for r in roles)):
            raise ActionError('Ozon не подтвердил право ключа на эту операцию.')

    def propose_card(self,key,args,action):
        import ozon_card_actions
        if (not key.startswith('oc_') or not self.portal.external_keys.active(key)
                or not external_keys.ozon_development_write_enabled()):
            raise ActionError('Нужен включённый отдельный ключ для карточек Ozon.')
        request={'market':'ozon_card','action':action,'input':{k:v for k,v in args.items() if k!='request_id'}}
        with self.db() as db:
            self.cleanup(db)
            old=db.execute('SELECT * FROM proposals WHERE key_id=? AND request_id=?',(key,args['request_id'])).fetchone()
            if old:
                self.require_client(db,old['id'])
                saved=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(old['id'],)).fetchone()
                if not saved or self.decrypt(old['id'],'checked-price',saved[0])['request']!=request:
                    raise ActionError('Этот request_id использован для другой заявки.')
                result=self.receipt(old)
                result['preview']=self.decrypt(old['id'],'checked-price',saved[0])['preview']
                result['approval_url']=self.portal.login.origin+'/settings/catalog#proposal-'+old['id']
                return result
        operation='ozon_update_characteristics' if action=='attributes' else 'ozon_post_v2_product_pictures_import'
        slot,creds,version=self.account(market_catalog.routes()[operation])
        try:
            self.card_permission(creds,operation)
            checked=ozon_card_actions.preview(self.card_reader(creds),action,request['input'])
        except ozon_card_actions.CardConflict as exc:
            return {'status':'conflict','reason':'card_changed','current_revision':exc.revision}
        except Exception:
            raise ActionError('Не удалось проверить карточку или изображения. Запись не выполнялась.') from None
        result=self.propose(key,{'operation_id':checked['operation_id'],'input':checked['input'],
                                 'request_id':args['request_id']},
            checked={'slot':slot,'version':version,'request':request,'preview':checked})
        result.update(preview=checked,approval_url=self.portal.login.origin+'/settings/catalog#proposal-'+result['proposal_id'])
        return result

    def owner_confirmation_token(self,p,csrf):
        token=secrets.token_urlsafe(32)
        hashed=_version([p['id'],p['key_id'],p['slot'],p['version'],p['fingerprint'],csrf,token])
        with self.db() as db:
            row=db.execute("SELECT 1 FROM proposals WHERE id=? AND status='pending' AND expires>?",(p['id'],self.now())).fetchone()
            if not row:
                raise ActionError('Запрос отсутствует или просрочен.')
            self.event(db,p['id'],'owner_token:'+hashed)
        return token

    def owner_token_valid(self,db,p,fields):
        token=fields.get('confirm_token','')
        if not isinstance(token,str) or not re.fullmatch(r'[A-Za-z0-9_-]{43}',token):
            return False
        hashed=_version([p['id'],p['key_id'],p['slot'],p['version'],p['fingerprint'],fields.get('csrf',''),token])
        return bool(db.execute('SELECT 1 FROM events WHERE proposal=? AND event=?',
                               (p['id'],'owner_token:'+hashed)).fetchone())

    def check_card(self,key,pid):
        with self.db() as db:
            row=db.execute('SELECT * FROM proposals WHERE id=? AND key_id=?',(pid,key)).fetchone()
            proof=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(pid,)).fetchone()
            if not row or not proof:
                raise ActionError('Запрос карточки не найден.')
            self.require_client(db,pid)
            details=self.decrypt(pid,'checked-price',proof[0])
            row=dict(row)
        if details['request'].get('market')!='ozon_card':
            raise ActionError('Этот запрос не относится к карточке.')
        if row['status'] not in ('accepted','unknown'):
            return {'proposal_id':pid,'proposal_status':row['status'],
                    'verification':{'status':'unknown','reason':'not_dispatched'}}
        route=market_catalog.routes()[row['operation']]
        slot,creds,version=self.account(route)
        if slot!=row['slot'] or version!=row['version']:
            return {'proposal_id':pid,'proposal_status':row['status'],
                    'verification':{'status':'unknown','reason':'credential_changed'}}
        try:
            import ozon_card_actions
            result=self.card_reader(creds)('ozon_card_snapshot',ozon_card_actions.selector(details['request']['input']))
            card,=result['items']
            verification=ozon_card_actions.verify(details['preview'],card)
        except Exception:
            verification={'status':'unknown','reason':'readback_unavailable','causality_confirmed':False}
        else:
            outcome=self.decrypt(pid,'result',row['result']) if row['result'] else {}
            try:
                task=ozon_card_actions.task_status(self.checked_read(creds),details['preview'],outcome)
            except Exception:
                task={'status':'unknown','reason':'task_status_unavailable'}
            verification['provider_task']=task
            if details['request']['action'] in ('media','restore'):
                try:
                    pictures=ozon_card_actions.media_status(self.checked_read(creds),card)
                except Exception:
                    pictures={'status':'unknown','reason':'pictures_read_unavailable'}
                verification['pictures']=pictures
            else:
                pictures=None
            if task['status']=='failed' or (pictures and pictures['status']=='rejected'):
                verification.update(status='rejected',reason='provider_reported_error')
            elif verification['status']=='verified' and (task['status']!='imported' or
                    (pictures and pictures['status']!='current_matches')):
                verification.update(status='partially_verified',reason='task_or_pictures_not_confirmed')
        return {'proposal_id':pid,'proposal_status':row['status'],'verification':verification}

    def receipt(self,row):
        result=dict(proposal_id=row['id'],operation_id=row['operation'],status=row['status'],
                    created_at=row['created'],expires_at=row['expires'])
        if row['operation']==ozon_review_reply.OPERATION and row['status']=='pending' and not row['key_id'].startswith('rv_'):
            result['approval_url']=self.portal.login.origin+'/settings/catalog#proposal-'+row['id']
        if row['result']:
            result['outcome']=self.decrypt(row['id'],'result',row['result'])
            if row['operation']==ozon_review_reply.OPERATION:
                result.update({field:result['outcome'][field] for field in ('comment_id','publication_confirmed')
                               if field in result['outcome']})
        return result

    def status(self,key,pid):
        with self.db() as db:
            self.cleanup(db)
            row=db.execute('SELECT * FROM proposals WHERE id=? AND key_id=?',(pid,key)).fetchone()
            if row is None:
                raise ActionError('Запрос с таким идентификатором у этого ключа отсутствует.')
            self.require_client(db,pid)
            return self.receipt(row)

    def owns_wb_report(self, key, route, task, creds):
        """Only an approved report for this key, endpoint and unchanged seller."""
        if not market_transport.valid_task("wb", task):
            return False
        base = route["path"].split("/tasks/", 1)[0]
        create = next((row for row in market_catalog.routes().values()
                       if row["host"] == route["host"] and row["path"] == base
                       and row["category"] == "write" and row["effect"] == "report_job"), None)
        if create is None:
            return False
        slot, original, version = self.account(create)
        if creds != original:
            from market_history import claims
            seller = claims(original.get("api_token")).get("sid")
            if not seller or claims(creds.get("api_token")).get("sid") != seller:
                return False
        with self.db() as db:
            rows = db.execute("""SELECT id,result FROM proposals WHERE key_id=? AND operation=?
                AND slot=? AND version=? AND status='accepted' AND created>? AND result IS NOT NULL""",
                (key, create["operation_id"], slot, version, self.now() - 86400))
            for pid, blob in rows:
                outcome = self.decrypt(pid, "result", blob)
                data = (outcome.get("data") or {}).get("data") or {}
                if data.get("taskId") == task:
                    self.require_client(db,pid)
                    return True
        return False

    def check_checked(self,key,pid):
        import price_promo_ozon, price_promo_wb
        with self.db() as db:
            row=db.execute('SELECT * FROM proposals WHERE id=? AND key_id=?',(pid,key)).fetchone()
            proof=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(pid,)).fetchone()
            if not row or not proof:
                raise ActionError('Заявка не найдена или не относится к проверяемым ценам и акциям.')
            self.require_client(db,pid)
            request=self.decrypt(pid,'checked-price',proof[0])['request']
            outcome=self.decrypt(pid,'result',row['result']) if row['result'] else {}
            row=dict(row)
        if row['status'] not in ('accepted','unknown'):
            return {'proposal_id':pid,'proposal_status':row['status'],
                    'verification':{'status':'unknown','reason':'not_dispatched','causality_confirmed':False}}
        route=market_catalog.routes().get(row['operation'])
        if route is None:
            raise ActionError('Маршрут площадки недоступен.')
        slot,creds,version=self.account(route)
        if slot!=row['slot'] or version!=row['version']:
            return {'proposal_id':pid,'proposal_status':row['status'],
                    'verification':{'status':'unknown','reason':'credential_changed','causality_confirmed':False}}
        module=price_promo_ozon if request['market']=='ozon' else price_promo_wb
        values=dict(request['input'])
        if request['market']=='ozon' and request['action']=='extend_min_price_timer':
            values['timer_before']=self.decrypt(pid,'checked-price',proof[0])['preview']['observations']['timer_before']
        if request['market']=='wb':
            provider_data=outcome.get('data')
            provider_data=provider_data.get('data') if isinstance(provider_data,dict) else None
            upload_id=(provider_data.get('uploadID') if request['action']=='add_promotion' else provider_data.get('id')) if isinstance(provider_data,dict) else None
            if type(upload_id) is not int or upload_id <= 0:
                return {'proposal_id':pid,'proposal_status':row['status'],
                        'verification':{'status':'unknown','reason':'upload_id_unavailable','causality_confirmed':False}}
            values.pop('upload_now',None)
            values['upload_id']=upload_id
        try:
            verification=module.check_application(self.checked_read(creds),action=request['action'],**values)
        except Exception:
            verification={'status':'unknown','reason':'provider_verification_unavailable','causality_confirmed':False}
        return {'proposal_id':pid,'proposal_status':row['status'],'verification':verification}

    @contextmanager
    def dispatch_lock(self):
        # Process death releases the lock. The committed unknown receipt remains.
        with exclusive(self.path+'.lock'):
            yield

    def pause(self,paused):
        with self.db() as db:
            db.execute('UPDATE control SET paused=? WHERE id=1',(int(paused),))
            self.event(db,None,'paused' if paused else 'resumed')
        if paused:
            with self.dispatch_lock(), exclusive(self.path+'.wire.lock'):
                pass

    def decision(self,pid,action,fields):
        if not re.fullmatch(r'[0-9a-f]{32}',pid):
            raise ActionError('Некорректный номер операции.')
        if action=='approve':
            with self.db() as db:
                checked=db.execute('SELECT 1 FROM checked_price_proposals WHERE proposal=?',(pid,)).fetchone()
            if checked:
                # Serialize checked approvals from provider read through send.
                # Pause never acquires this lock and can stop a waiting read.
                with exclusive(self.path+'.checked.lock'):
                    return self._decision(pid,action,fields)
        return self._decision(pid,action,fields)

    def _decision(self,pid,action,fields,*,review_digest=None):
        reconciles=action in ('reconciled_applied','reconciled_absent')
        # Provider reads must not hold either the SQLite writer or the dispatch
        # lock: the owner's stop action must be able to complete during a stall.
        verified_blob=verified_current=verified_version=None
        if action=='approve':
            with self.db() as db:
                candidate=db.execute('SELECT * FROM proposals WHERE id=?',(pid,)).fetchone()
                stored=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(pid,)).fetchone()
                stopped=db.execute('SELECT paused FROM control WHERE id=1').fetchone()[0]
                if candidate and candidate['status']=='pending' and candidate['key_id'].startswith(('oc_','op_')):
                    if (not external_keys.ozon_development_write_enabled() or
                            not self.owner_token_valid(db,candidate,fields)):
                        raise ActionError('Подтвердите действующие условия в кабинете.')
            if candidate and candidate['status']=='pending' and stored:
                if stopped or fields.get('confirm')!='yes' or not hmac.compare_digest(fields.get('fingerprint',''),candidate['fingerprint']):
                    raise ActionError('Проверьте параметры и разрешение на отправку.')
                route=market_catalog.routes().get(candidate['operation'])
                if route is None:
                    raise ActionError('Маршрут площадки недоступен.')
                slot,creds,verified_version=self.account(route)
                if slot!=candidate['slot'] or verified_version!=candidate['version']:
                    raise ActionError('Ключ площадки заменён. Создайте новый запрос.')
                verified_blob=bytes(stored[0])
                details=self.decrypt(pid,'checked-price',verified_blob)
                request=details['request']
                if request['market']=='wb' and not market_transport._wb_personal(creds.get('api_token','')):
                    raise ActionError('Для проверки и отправки нужен персональный или сервисный токен WB.')
                import price_promo_ozon, price_promo_wb, ozon_card_actions
                module=price_promo_ozon if request['market']=='ozon' else price_promo_wb
                try:
                    if request['market']=='ozon_card' or candidate['key_id'].startswith('op_'):
                        self.card_permission(creds,candidate['operation'])
                    verified_current=(ozon_card_actions.preview(self.card_reader(creds),request['action'],request['input'])
                                      if request['market']=='ozon_card' else
                                      module.verified_preview(self.checked_read(creds),action=request['action'],
                                          **request['input'],**({'require_identity':True,'allow_threshold_removal':True,
                                              'allow_timer':True,'allow_auto_schedule':True}
                                           if candidate['key_id'].startswith('op_') else {})))
                except Exception:
                    raise ActionError('Не удалось повторно проверить данные площадки. Отправка не выполнена.') from None
                if request['market']=='wb':
                    # The verified reader and writer share WB's 600ms quota.
                    # The shared limiter still enforces any longer Retry-After.
                    time.sleep(1.05)
        with self.dispatch_lock(), (exclusive(self.path+'.wire.lock') if reconciles else nullcontext()):
            with self.db() as db:
                db.execute('BEGIN IMMEDIATE')
                self.cleanup(db)
                p=db.execute('SELECT * FROM proposals WHERE id=?',(pid,)).fetchone()
                if not p:
                    raise ActionError('Операция отсутствует.')
                if action in ('reconciled_applied','reconciled_absent'):
                    evidence=fields.get('evidence','').strip()
                    if p['status']!='unknown' or not 4<=len(evidence)<=200:
                        raise ActionError('Для сверки укажите проверенный документ или номер операции в кабинете площадки.')
                    db.execute('UPDATE proposals SET status=?,result=? WHERE id=?',(action,self.encrypt(pid,'result',{'owner_evidence':evidence}),pid))
                    self.event(db,pid,action)
                    return
                if p['status']!='pending':
                    raise ActionError('Этот запрос уже обработан или просрочен.')
                if action=='reject':
                    db.execute("UPDATE proposals SET status='rejected',body=NULL WHERE id=?",(pid,))
                    self.event(db,pid,'rejected')
                    return
                row=market_catalog.routes().get(p['operation'])
                scoped=p['key_id'].startswith('rv_')
                if scoped:
                    self.require_client(db,pid)
                    if (not self.subject or not review_digest or p['operation']!=ozon_review_reply.OPERATION
                            or not hmac.compare_digest(review_digest,p['request_id'])):
                        raise ActionError('Подтвердите ответ в приложении, где был создан предпросмотр.')
                elif review_digest is not None:
                    raise ActionError('Подтверждение не соответствует заявке.')
                check=db.execute('SELECT details FROM checked_price_proposals WHERE proposal=?',(pid,)).fetchone()
                details=self.decrypt(pid,'checked-price',check[0]) if check else None
                if row and checked_price_route(row) and not check:
                    raise ActionError('Старая заявка не содержит проверки площадки. Отклоните её и создайте новую.')
                if row and card_route(row) and (not check or details['request'].get('market')!='ozon_card'):
                    raise ActionError('Изменение карточки требует проверенного предпросмотра.')
                if p['key_id'].startswith(('oc_','op_')):
                    if not external_keys.ozon_development_write_enabled():
                        raise ActionError('Изменения Ozon остановлены.')
                    if not self.owner_token_valid(db,p,fields):
                        raise ActionError('Подтвердите действующие условия в кабинете.')
                contract=checked_contract(row,details['request']) if check and row else _contract_version(row) if row else ''
                if (action!='approve' or row is None or row['category']!='write' or not hmac.compare_digest(contract,p['contract'])
                        or not hmac.compare_digest(fields.get('fingerprint',''),p['fingerprint']) or fields.get('confirm')!='yes'):
                    raise ActionError('Проверьте актуальные параметры и подтвердите отправку.')
                if publication(row) and fields.get('rights')!='yes':
                    raise ActionError('Для публикации подтвердите права на модель.')
                if db.execute('SELECT paused FROM control WHERE id=1').fetchone()[0] or not self.portal.external_keys.active(p['key_id']):
                    raise ActionError('Запись остановлена или ключ приложения отозван.')
                if db.execute("SELECT COUNT(*) FROM events WHERE event='owner_approved' AND at>?",(self.now()-3600,)).fetchone()[0]>=10:
                    raise ActionError('Достигнут лимит десяти отправок в час.')
                slot,creds,version=self.account(row)
                if slot!=p['slot'] or version!=p['version']:
                    raise ActionError('Ключ площадки заменён. Создайте новый запрос.')
                inputs=self.decrypt(pid,'input',p['body'])
                if fingerprint(row['operation_id'],inputs)!=p['fingerprint']:
                    raise ActionError('Параметры запроса изменились.')
                market_catalog.build_request(row,inputs,creds,confirmed_review=scoped)
                if check:
                    if (verified_blob is None or not hmac.compare_digest(bytes(check[0]),verified_blob)
                            or verified_version!=version or verified_current is None):
                        raise ActionError('Результат проверки устарел. Повторите подтверждение.')
                    if not hmac.compare_digest(_version(verified_current),_version(details['preview'])):
                        raise ActionError('Данные площадки изменились. Создайте и проверьте новую заявку.')
                if ozon_review_reply.is_reply_route(row):
                    review_id=inputs['body']['review_id']
                    if self.reply_reservation(db,review_id,exclude=pid):
                        raise ActionError('По этому отзыву уже есть заявка, ответ или результат, требующий сверки.')
                    db.execute('INSERT OR REPLACE INTO ozon_review_replies VALUES(?,?)',(_version(review_id),pid))
                db.execute("UPDATE proposals SET status='unknown' WHERE id=?",(pid,))
                self.event(db,pid,'owner_approved')
            args={'operation_id':row['operation_id'],'input':inputs,'request_id':p['request_id']}
            try:
                if self.portal.gateway is self.portal.native_provider:
                    result=self.portal.native_provider('market_api_propose',args,creds,self.portal.finance_gate_dir,
                                                       dispatch={'journal':self.path,'proposal':pid})
                else:
                    result=self.portal.gateway('market_api_propose',args,creds)
                status=result.get('operation_status','unknown')
                if status not in ('accepted','denied','held','unknown'):
                    status='unknown'
            except urllib.error.HTTPError as error:
                status='denied' if error.code in (400,401,403,404,405,413,415,422,429) else 'unknown'
                result={'http_status':error.code}
                if error.code==429:
                    result['retry_after_seconds']=getattr(error,'retry_after_seconds',None)
                error.close()
            except finance_gate.GateError as error:
                status='held' if error.reason in ('busy','cooldown','retry_time_unknown') else 'unknown'
                result={'reason':error.reason,'retry_after_seconds':error.retry_after_seconds}
            except finance_gate.LocalPreparationError:
                status,result='held',{'reason':'local_preparation'}
            except Exception:
                status,result='unknown',{'reason':'check_marketplace_before_retry'}
            with self.db() as db:
                db.execute('UPDATE proposals SET status=?,result=? WHERE id=?',(status,self.encrypt(pid,'result',result),pid))
                self.event(db,pid,status)


def publication(row):
    return row.get('requires_rights',False) or row['path'] in ('/v3/product/import','/v1/product/import-by-sku','/v1/product/unarchive',
        '/v2/product/pictures/import','/v1/product/attributes/update',
        '/content/v2/cards/upload','/content/v2/cards/update',
        '/content/v2/cards/recover','/content/v2/cards/upload/add','/content/v3/media/file','/content/v3/media/save')


def display_inputs(value):
    if isinstance(value,dict):
        return {k:display_inputs(v) for k,v in value.items()}
    if isinstance(value,list):
        return [display_inputs(v) for v in value]
    if isinstance(value,str) and len(value)>8192:
        return {'length':len(value),'sha256_utf8':hashlib.sha256(value.encode()).hexdigest(),'preview':value[:120]}
    return value


def owner_page(store,csrf,fresh):
    esc=lambda v:html.escape(str(v),quote=True)
    hidden='<input type="hidden" name="csrf" value="'+esc(csrf)+'">'
    def form(action,extra='',label=None):
        return ('<form method="post" action="/settings/catalog">'+hidden+'<input type="hidden" name="action" value="'+action+'">'+extra
                +'<button>'+esc(label or action)+'</button></form>')
    with store.db() as db:
        store.cleanup(db)
        paused=db.execute('SELECT paused FROM control WHERE id=1').fetchone()[0]
        rows=db.execute("SELECT * FROM proposals ORDER BY (status IN ('pending','unknown')) DESC,created DESC,id DESC LIMIT 60").fetchall()
        checked={r['proposal']:r['details'] for r in db.execute('SELECT proposal,details FROM checked_price_proposals')}
    content='<main id="content"><p><a href="/settings">Настройки</a></p><h1>Операции маркетплейсов</h1>'
    content+='<p>'+('Отправка остановлена.' if paused else 'Каждую отправку подтверждает владелец. До десяти отправок в час.')+'</p>'
    content+=form('resume' if paused else 'pause',label='Возобновить отправку' if paused else 'Остановить отправку')
    if not fresh:
        content+='<p>Для подтверждения операции и изменения ключей войдите заново по ссылке из письма.</p>'
    if fresh:
        content+='<details><summary>Ключи площадок для записи</summary><p>Можно указать отдельные ключи. По умолчанию используется сохранённый ключ кабинета с выданными площадкой правами.</p>'
        for provider,fields in [('ozon_write',('client_id','api_key')),('wb_write',('api_token',))]:
            content+='<form method="post" action="/settings">'+hidden+'<input type="hidden" name="provider" value="'+provider+'">'
            for field in fields:
                label={'client_id':'Ozon Client ID','api_key':'Ozon API Key','api_token':'Токен WB для записи'}[field]
                content+='<label>'+label+'<input type="password" name="'+field+'" maxlength="2048" required autocomplete="off"></label>'
            content+='<button>Сохранить</button></form>'
        content+='</details>'
        content+='<details><summary>Токен WB Цифровой</summary><p>Для работы с предложениями, контентом и ключами активации используйте токен из кабинета WB Цифровой. Дерево категорий доступно без токена.</p>'
        content+='<form method="post" action="/settings">'+hidden+'<input type="hidden" name="provider" value="wb_digital"><label>Токен WB Цифровой<input type="password" name="digital_token" maxlength="2048" required autocomplete="off"></label><button>Сохранить</button></form></details>'
        content+='<details><summary>Категорийные ключи WB для каталога</summary>'
        for slot,label in market_catalog.WB_EXTRA.values():
            content+='<form method="post" action="/settings">'+hidden+'<input type="hidden" name="provider" value="'+slot+'"><label>'+label+'<input type="password" name="api_token" maxlength="2048" required autocomplete="off"></label><button>Сохранить</button></form>'
        content+='</details>'
    if not rows:
        content+='<p>Запросов от приложений пока нет.</p>'
    clients={identifier:name for identifier,name,_,_ in store.portal.external_keys.list_active()}
    for p in rows:
        row=market_catalog.routes().get(p['operation'])
        title=row['title'] if row else p['operation']
        content+='<section class="market-card" id="proposal-'+esc(p['id'])+'"><h2>'+esc(title)+'</h2><p>'+esc(STATUS[p['status']])+'</p><p><code>'+esc(p['operation'])+'</code> · '+esc(p['id'])+'</p>'
        content+='<p>Приложение '+esc(clients.get(p['key_id'],'(ключ отозван)'))+' · Ключ кабинета '+esc(p['slot'])+' · версия '+esc(p['version'][:12])+'</p>'
        if p['status']=='pending' and row:
            try:
                slot,account,version=store.account(row)
                if slot==p['slot'] and version==p['version'] and row['market']=='ozon':
                    content+='<p>Ozon Client ID '+esc(account['client_id'])+'</p>'
            except ActionError:
                pass
        pid='<input type="hidden" name="pid" value="'+esc(p['id'])+'">'
        if row:
            content+='<p><code>'+esc(row['method']+' '+row['host']+row['path'])+'</code></p>'
        if p['body']:
            inputs=store.decrypt(p['id'],'input',p['body'])
            if row and row.get('restricted_data')=='activation_keys' and isinstance(inputs.get('body'),dict):
                keys=inputs['body'].get('keys')
                if isinstance(keys,list):
                    inputs['body']['keys']={'count':len(keys),'sha256':_version(keys)}
            content+='<details'+(' open' if p['status']=='pending' else '')+'><summary>Параметры запроса</summary><pre>'+esc(json.dumps(display_inputs(inputs),ensure_ascii=False,indent=2))+'</pre></details>'
        if p['id'] in checked:
            details=store.decrypt(p['id'],'checked-price',checked[p['id']])
            content+='<details open><summary>Проверенные данные и возможные последствия</summary><pre>'+esc(json.dumps(display_inputs(details['preview']),ensure_ascii=False,indent=2))+'</pre></details>'
            content+='<p>Площадка будет проверена повторно перед отправкой. Её данные могут измениться между проверкой и обработкой запроса.</p>'
        if p['result']:
            content+='<details><summary>Результат</summary><pre>'+esc(_json(display_inputs(store.decrypt(p['id'],'result',p['result']))))+'</pre></details>'
        if fresh and p['status']=='pending' and row:
            fields=pid+'<input type="hidden" name="fingerprint" value="'+esc(p['fingerprint'])+'"><label><input type="checkbox" name="confirm" value="yes" required>Подтверждаю отправку этих параметров в кабинет площадки</label>'
            if p['key_id'].startswith(('oc_','op_')) and external_keys.ozon_development_write_enabled():
                fields+='<input type="hidden" name="confirm_token" value="'+esc(store.owner_confirmation_token(p,csrf))+'">'
            if publication(row):
                fields+='<label><input type="checkbox" name="rights" value="yes" required>Права на модель улажены</label>'
            if p['key_id'].startswith('rv_'):
                content+='<p>Подтверждение ответа выполняется в приложении, запросившем предпросмотр.</p>'
            elif not paused:
                content+=form('approve',fields,'Подтвердить и отправить')
            content+=form('reject',pid,'Отклонить')
        if fresh and p['status']=='unknown':
            evidence=pid+'<label>Проверенный номер операции или документ на площадке<input name="evidence" required minlength="4" maxlength="200"></label>'
            content+=form('reconciled_applied',evidence,'Подтвердить выполнение после сверки')+form('reconciled_absent',evidence,'Зафиксировать отсутствие изменения после сверки')
        content+='</section>'
    return document('Операции маркетплейсов',content+'</main>')


def handle(portal,e,method,session,now,body,reply,start):
    store=Store(portal)
    fresh=session[0]-43200>=now-300
    if method=='GET':
        return reply(owner_page(store,session[1],fresh))
    if e.get('HTTP_ORIGIN')!=portal.login.origin:
        return reply('Forbidden','403 Forbidden')
    fields=parse_qs(body('application/x-www-form-urlencoded'),max_num_fields=8,keep_blank_values=True,strict_parsing=True)
    if any(len(v)!=1 for v in fields.values()):
        raise ValueError('Duplicate fields')
    fields={k:v[0] for k,v in fields.items()}
    if not hmac.compare_digest(fields.get('csrf',''),session[1]):
        return reply('Forbidden','403 Forbidden')
    action=fields.get('action')
    if action!='pause' and not fresh:
        return reply('Для этого действия войдите заново по ссылке из письма.','403 Forbidden')
    if action in ('pause','resume'):
        store.pause(action=='pause')
    else:
        store.decision(fields.get('pid',''),action,fields)
    start('303 See Other',[('Location','/settings/catalog'),('Cache-Control','no-store'),('Content-Length','0')])
    return [b'']
