"""Isolated email-login prototype. No marketplace data or credentials included."""
from ui import document, CSP
import base64, hashlib, hmac, html, logging, os, re, secrets, smtplib, sqlite3, ssl, time
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from urllib.parse import parse_qs, urlsplit
from http.cookies import SimpleCookie

log = logging.getLogger(__name__)

# A fragment never reaches the reverse proxy. Strip it from browser history
# before transferring the value to the same-origin confirmation form.
ENTRY_SCRIPT = """(function(){
const value=location.hash.slice(1);
history.replaceState(null,"","/auth/entry");
if(!/^token=[A-Za-z0-9_-]{43}$/.test(value))return;
const form=document.getElementById("entry");
form.elements.token.value=value.slice(6);
form.submit();
})();"""
ENTRY_HASH = base64.b64encode(hashlib.sha256(ENTRY_SCRIPT.encode()).digest()).decode()
ENTRY_CSP = CSP.replace("script-src ", "script-src 'sha256-"+ENTRY_HASH+"' ")


def _totp_step(key, code, now):
    from cryptography.hazmat.primitives.hashes import SHA1
    from cryptography.hazmat.primitives.twofactor.totp import TOTP
    if not re.fullmatch('[0-9]{6}', code):
        return None
    totp = TOTP(key, 6, SHA1(), 30)
    step = int(now // 30)
    for candidate in (step, step-1, step+1):
        if candidate >= 0 and hmac.compare_digest(totp.generate(candidate*30), code.encode()):
            return candidate
    return None


class MailDeliveryUncertain(Exception):
    """The message may have been accepted; do not repeat it blindly."""


def _mail_failure_reason(error):
    # SMTP exception messages can contain credentials, addresses or message data.
    if isinstance(error, smtplib.SMTPAuthenticationError): return 'authentication_rejected'
    if isinstance(error, ssl.SSLCertVerificationError): return 'certificate_rejected'
    if isinstance(error, smtplib.SMTPRecipientsRefused): return 'recipient_rejected'
    if isinstance(error, smtplib.SMTPResponseException): return 'smtp_rejected'
    if isinstance(error, TimeoutError): return 'timeout'
    if isinstance(error, OSError): return 'connection_error'
    return 'internal_error'


def _close_smtp(smtp):
    if smtp is not None:
        try: smtp.close()
        except Exception: pass


def send_login_email(recipient, link, sender, password):
    """Retry only before message submission; preserve links on uncertain outcomes."""
    msg=EmailMessage(); msg['From']=sender; msg['To']=recipient; msg['Subject']='Вход в SIDZEN'
    msg['Date']=formatdate(usegmt=True); msg['Message-ID']=make_msgid(domain='3dprinta.shop')
    msg.set_content('Для входа откройте ссылку и нажмите «Продолжить». Ссылка действует 15 минут и работает один раз.\n\n'+link+'\n\nЕсли вы не запрашивали вход, проигнорируйте письмо.')
    smtp = None
    for attempt in range(2):
        try:
            smtp=smtplib.SMTP_SSL('smtp.spaceweb.ru',465,timeout=15,context=ssl.create_default_context())
            smtp.login(sender,password)
            break
        except (smtplib.SMTPResponseException, ssl.SSLCertVerificationError):
            _close_smtp(smtp)
            raise
        except OSError:
            _close_smtp(smtp)
            smtp = None
            if attempt: raise
            time.sleep(0.5)
        except Exception:
            _close_smtp(smtp)
            raise
    try:
        refused=smtp.send_message(msg)
        if refused: raise smtplib.SMTPRecipientsRefused(refused)
    except (smtplib.SMTPResponseException, smtplib.SMTPRecipientsRefused):
        raise
    except Exception:
        # DATA may have been accepted before a disconnect or timeout. Retrying
        # could duplicate the email; deleting the link could invalidate it.
        raise MailDeliveryUncertain() from None
    finally:
        _close_smtp(smtp)


class LoginApp:
    def __init__(self, db, secret, base_url, recipient='maksim@kuchermg.ru', mailer=None, clock=time.time, *, totp_key=None):
        if totp_key is not None and (not isinstance(totp_key, bytes) or len(totp_key) != 20):
            raise ValueError('Invalid authenticator configuration')
        self.totp_key = totp_key
        if len(secret) < 32: raise ValueError('SESSION_SECRET must be at least 32 characters')
        u=urlsplit(base_url)
        if u.scheme != 'https' or not u.netloc or u.path not in ('','/') or u.query or u.fragment or u.username: raise ValueError('HTTPS origin required')
        self.db,self.secret,self.origin,self.recipient,self.mailer,self.clock=db,secret,base_url.rstrip('/'),recipient.lower(),mailer,clock
        with self.connect() as c:
            c.executescript('CREATE TABLE IF NOT EXISTS tokens(hash TEXT PRIMARY KEY, expires REAL); CREATE TABLE IF NOT EXISTS sessions(hash TEXT PRIMARY KEY, expires REAL, csrf TEXT); CREATE TABLE IF NOT EXISTS attempts(bucket TEXT, at REAL); CREATE INDEX IF NOT EXISTS attempts_bucket ON attempts(bucket,at);')
    def connect(self):
        c=sqlite3.connect(self.db,timeout=5); c.execute('PRAGMA busy_timeout=5000'); return c
    def digest(self,value): return hashlib.sha256(value.encode()).hexdigest()
    def session_hash(self,sid):
        if self.totp_key is None:
            return self.digest(sid)
        # A session issued without a second factor (or under an old seed)
        # must not survive enabling or rotating that factor.
        return hmac.new(self.totp_key,b'portal-session\x00'+sid.encode(),hashlib.sha256).hexdigest()
    def sign(self,value): return hmac.new(self.secret.encode(),value.encode(),hashlib.sha256).hexdigest()
    def cookies(self,e):
        c=SimpleCookie()
        try:c.load(e.get('HTTP_COOKIE',''))
        except Exception:return {}
        return {k:v.value for k,v in c.items()}
    def permit(self,bucket,limit,window,busy_timeout_ms=None):
        now=self.clock()
        with self.connect() as c:
            if busy_timeout_ms is not None: c.execute('PRAGMA busy_timeout='+str(int(busy_timeout_ms)))
            c.execute('BEGIN IMMEDIATE'); c.execute('DELETE FROM attempts WHERE at < ?', (now-86400,))
            n=c.execute('SELECT count(*) FROM attempts WHERE bucket=? AND at>?',(bucket,now-window)).fetchone()[0]
            if n>=limit:return False
            c.execute('INSERT INTO attempts VALUES(?,?)',(bucket,now)); return True
    def __call__(self,e,start):
        status='200 OK'; headers=[]
        def reply(body,code='200 OK',extra=(),policy=CSP):
            if not body.lstrip().lower().startswith('<!doctype'): body=document('Кабинет', '<h1>Кабинет</h1><p>'+body+'</p>', auth=True)
            data=body.encode(); start(code,[('Content-Type','text/html; charset=utf-8'),('Content-Length',str(len(data))),('Cache-Control','no-store'),('Referrer-Policy','strict-origin'),('X-Content-Type-Options','nosniff'),('Content-Security-Policy',policy),*extra]); return [data]
        def cookie(name,value,age):return ('Set-Cookie',f'{name}={value}; Path=/; Secure; HttpOnly; SameSite=Strict; Max-Age={age}')
        def form(title,action,fields):return document(title,f'<p class="eyebrow">Личный кабинет</p><h1>{title}</h1><p>Войдите по одноразовой ссылке из письма. Пароль не нужен.</p><form method="post" action="{action}">{fields}<button>Продолжить</button></form><p class="fineprint">Ссылка действует 15 минут и работает один раз. Используйте тот же браузер для подтверждения входа.</p>',auth=True)
        def recovery(title, message, code):
            # Only fixed application text. Never reflect the link, token, email or cookies.
            page=document(title,'<p class="eyebrow">Вход в кабинет</p><h1>'+title+'</h1><p>'+message+'</p><p>Ссылка действует 15 минут и подходит для одного входа. Новую ссылку нужно запросить вручную: письмо не отправляется автоматически.</p><p><a class="button" href="/">Запросить новую ссылку или открыть кабинет</a></p>',auth=True)
            return reply(page,code)
        if e.get('HTTP_HOST')!=urlsplit(self.origin).netloc:return reply('Invalid host','400 Bad Request')
        path=e.get('PATH_INFO','/'); method=e.get('REQUEST_METHOD','GET'); values={}
        if method not in ('GET','POST'):return reply('Method not allowed','405 Method Not Allowed')
        if method=='POST':
            if e.get('HTTP_ORIGIN')!=self.origin:return reply('Forbidden','403 Forbidden')
            if e.get('CONTENT_TYPE','').split(';')[0]!='application/x-www-form-urlencoded':return reply('Unsupported content type','415 Unsupported Media Type')
            try: length=int(e.get('CONTENT_LENGTH','0'))
            except ValueError:return reply('Invalid request','400 Bad Request')
            if not 0<length<=4096:return reply('Request too large','413 Payload Too Large')
            try:
                values=parse_qs(e['wsgi.input'].read(length).decode('utf-8'),max_num_fields=8,keep_blank_values=True,errors='strict')
                if any(len(v)!=1 for v in values.values()):raise ValueError()
            except ValueError: return reply('Invalid request','400 Bad Request')
        get=lambda k:values.get(k,[''])[0]
        cs=self.cookies(e); now=self.clock()
        if path=='/' and method=='GET':
            sid=cs.get('__Host-sid','')
            with self.connect() as c: row=c.execute('SELECT csrf FROM sessions WHERE hash=? AND expires>?',(self.session_hash(sid),now)).fetchone() if sid else None
            if row:return reply(form('Вход выполнен','/logout',f'<input type="hidden" name="csrf" value="{row[0]}">')+'<p>Это прототип авторизации, не кабинет маркетплейса.</p>')
            return reply(form('Вход','/auth/request','<label for="login-email">Электронная почта</label><input id="login-email" name="email" type="email" required autocomplete="email" placeholder="you@example.ru">'))
        if path=='/auth/request' and method=='POST':
            generic=document('Проверьте почту','<p class="eyebrow">Следующий шаг</p><h1>Проверьте почту</h1><p>Если адрес разрешён и отправка доступна, вы получите письмо со ссылкой. Ссылка действует 15 минут.</p><p class="fineprint">Нет письма? Проверьте папку «Спам» или повторите запрос позже.</p><a href="/">Вернуться ко входу</a>',auth=True)
            allowed=self.permit('ip:'+self.digest(e.get('REMOTE_ADDR','unknown')),5,900)
            if not allowed:return reply(generic,'200 OK')
            if get('email').strip().lower()!=self.recipient:return reply(generic)
            if not self.permit('recipient',5,3600):return reply(generic)
            token=secrets.token_urlsafe(32); digest=self.digest(token)
            with self.connect() as c:
                c.execute('DELETE FROM tokens WHERE expires<=?',(now,)); c.execute('DELETE FROM sessions WHERE expires<=?',(now,)); c.execute('INSERT INTO tokens VALUES(?,?)',(digest,now+900))
            try:
                if self.mailer is None:raise RuntimeError('Mailer unavailable')
                self.mailer(self.recipient,self.origin+'/auth/entry#token='+token)
            except MailDeliveryUncertain:
                log.warning('Login email delivery outcome is uncertain')
            except Exception as error:
                with self.connect() as c:c.execute('DELETE FROM tokens WHERE hash=?',(digest,))
                log.warning('Login email was not sent: %s', _mail_failure_reason(error))
            return reply(generic)
        if path=='/auth/entry' and method=='GET' and not e.get('QUERY_STRING'):
            page=document('Переход ко входу','<h1>Переход ко входу</h1><p>Если форма не открылась, включите JavaScript и откройте ссылку из письма целиком.</p><form id="entry" method="post" action="/auth/link"><input type="hidden" name="token"></form><a href="/">Запросить новую ссылку</a><script>'+ENTRY_SCRIPT+'</script>',auth=True)
            return reply(page,policy=ENTRY_CSP)
        if path=='/auth/link':
            # Keep links that were already mailed valid until their 15-minute expiry.
            if method=='GET':
                if len(e.get('QUERY_STRING',''))>512:return recovery('Не удалось открыть ссылку','Ссылка повреждена или неполная. Откройте её целиком из письма либо запросите новую.','400 Bad Request')
                try: token=parse_qs(e.get('QUERY_STRING',''),max_num_fields=4).get('token',[''])[0]
                except ValueError:return recovery('Не удалось открыть ссылку','Ссылка повреждена или неполная. Откройте её целиком из письма либо запросите новую.','400 Bad Request')
            else:
                token=get('token') if set(values)=={'token'} and not e.get('QUERY_STRING') else ''
            if not re.fullmatch(r'[A-Za-z0-9_-]{40,64}',token):return recovery('Недействительная ссылка','Ссылка повреждена или неполная. Откройте её целиком из письма либо запросите новую.','400 Bad Request')
            nonce=secrets.token_urlsafe(24); signed=nonce+'.'+self.sign(nonce+':'+self.digest(token))
            fields=f'<input type="hidden" name="token" value="{html.escape(token,quote=True)}"><input type="hidden" name="csrf" value="{nonce}">'
            if self.totp_key is not None:
                fields+='<label for="otp">Код из приложения-аутентификатора</label><input id="otp" name="otp" type="text" inputmode="numeric" autocomplete="one-time-code" pattern="[0-9]{6}" maxlength="6" required>'
            # GET does not consume or authenticate. Scanners must not log users in.
            return reply(form('Подтвердить вход','/auth/confirm',fields),extra=[cookie('__Host-login',signed,900)])
        if path=='/auth/confirm' and method=='POST':
            token=get('token'); nonce=get('csrf'); login_cookie=cs.get('__Host-login','')
            if not re.fullmatch(r'[A-Za-z0-9_-]{43}',token) or not re.fullmatch(r'[A-Za-z0-9_-]{32}',nonce) or not re.fullmatch(r'[A-Za-z0-9_-]{32}\.[0-9a-f]{64}',login_cookie):return recovery('Не удалось подтвердить вход','Откройте ссылку из письма заново в том же браузере и подтвердите вход. Если это не помогает, запросите новую ссылку.','403 Forbidden')
            expected=nonce+'.'+self.sign(nonce+':'+self.digest(token))
            if not hmac.compare_digest(login_cookie,expected):return recovery('Не удалось подтвердить вход','Откройте ссылку из письма заново в том же браузере и подтвердите вход. Если это не помогает, запросите новую ссылку.','403 Forbidden')
            sid=secrets.token_urlsafe(32); csrf=secrets.token_urlsafe(24)
            with self.connect() as c:
                c.execute('BEGIN IMMEDIATE')
                token_hash=self.digest(token)
                if not c.execute('SELECT 1 FROM tokens WHERE hash=? AND expires>?',(token_hash,now)).fetchone():
                    return recovery('Ссылка истекла или уже использована','По этой ссылке больше нельзя войти. Запросите новую ссылку.','400 Bad Request')
                if self.totp_key is not None:
                    if c.execute("SELECT COUNT(*) FROM attempts WHERE bucket='otp' AND at>?",(now-300,)).fetchone()[0]>=5:
                        return recovery('Слишком много попыток','Повторите вход через 5 минут.','429 Too Many Requests')
                    step=_totp_step(self.totp_key,get('otp'),now)
                    if step is None or c.execute("SELECT 1 FROM attempts WHERE bucket='otp-used' AND at>=?",(step*30,)).fetchone():
                        c.execute("INSERT INTO attempts VALUES('otp',?)",(now,))
                        return recovery('Код не подошёл','Откройте ссылку из письма заново и введите новый код из приложения.','403 Forbidden')
                    c.execute("INSERT INTO attempts VALUES('otp-used',?)",(step*30,))
                c.execute('DELETE FROM tokens WHERE hash=?',(token_hash,))
                c.execute('INSERT INTO sessions VALUES(?,?,?)',(self.session_hash(sid),now+43200,csrf))
            return reply(document('Вход выполнен','<p class="eyebrow">Готово</p><h1>Вход выполнен</h1><p>Теперь можно перейти к подключению кабинетов.</p><a class="button" href="/">Открыть кабинет</a>',auth=True),extra=[cookie('__Host-sid',sid,43200),cookie('__Host-login','',0)])
        if path=='/logout' and method=='POST':
            sid=cs.get('__Host-sid',''); csrf=get('csrf')
            if not re.fullmatch(r'[A-Za-z0-9_-]{43}',sid) or not re.fullmatch(r'[A-Za-z0-9_-]{32}',csrf):return reply('Forbidden','403 Forbidden')
            with self.connect() as c:
                c.execute('BEGIN IMMEDIATE')
                row=c.execute('SELECT csrf FROM sessions WHERE hash=? AND expires>?',(self.session_hash(sid),now)).fetchone()
                if not row or not hmac.compare_digest(row[0],csrf):return reply('Forbidden','403 Forbidden')
                if get('scope')=='all' and get('confirm')=='yes':
                    c.execute('DELETE FROM sessions')
                    c.execute('DELETE FROM tokens')
                elif get('scope'):
                    return reply('Подтвердите завершение всех сеансов.','400 Bad Request')
                else:
                    c.execute('DELETE FROM sessions WHERE hash=?',(self.session_hash(sid),))
            return reply(document('Вы вышли','<h1>Вы вышли.</h1><p>Сеанс завершён. Сохранённые ключи остались на сервере.</p><a class="button" href="/">Войти снова</a>',auth=True),extra=[cookie('__Host-sid','',0)])
        return reply('Not found','404 Not Found')

def smtp_mailer(recipient,link):
    sender=os.environ['SMTP_USER']; password=os.environ['SMTP_PASSWORD']
    if sender!='no-reply@3dprinta.shop':raise ValueError('Unexpected sender')
    send_login_email(recipient,link,sender,password)

def create_app():
    return LoginApp(os.environ['DATABASE_PATH'],os.environ['SESSION_SECRET'],os.environ.get('BASE_URL','https://3dprinta.shop'),mailer=smtp_mailer)
