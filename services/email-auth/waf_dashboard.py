"""Owner-only display of sanitised WAF statistics produced by the local collector."""
from datetime import datetime, timedelta, timezone
import html
import json
import os
from pathlib import Path
import re
import stat

PATH = Path("/var/lib/3dprinta-waf/summary.json")
PROFILES = {
    "web":"Страницы", "login":"Вход", "catalog":"Каталог", "search":"Поиск",
    "save":"Изменения", "file":"Импорт и экспорт", "api":"API", "mcp":"MCP",
}
COUNTRIES = {"CN":"Китай", "UA":"Украина", "RU":"Россия", "ZZ":"Не определена"}
DECISIONS = {"geo":"По стране", "scanner":"Антисканер", "rate":"Лимит запросов", "crs":"Правила OWASP"}


def read_summary(path=PATH):
    fd = os.open(path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    try:
        info = os.fstat(fd)
        if (not stat.S_ISREG(info.st_mode) or info.st_size > 128_000 or
                (os.name != "nt" and (info.st_uid != 0 or info.st_mode & 0o022))):
            raise ValueError("invalid monitor file")
        with os.fdopen(fd, "rb", closefd=False) as stream:
            raw = stream.read(128_001)
        if len(raw) > 128_000:
            raise ValueError("invalid monitor file")
        data = json.loads(raw)
        if not isinstance(data, dict) or data.get("version") != 1:
            raise ValueError("invalid monitor data")
        return data
    finally:
        os.close(fd)


def _count(mapping, key):
    value = mapping.get(key, 0) if isinstance(mapping, dict) else 0
    return value if type(value) is int and 0 <= value <= 1_000_000_000 else 0


def _date(value):
    try:
        parsed = datetime.fromisoformat(value)
        if parsed.tzinfo is None:
            raise ValueError()
        return parsed.astimezone(timezone(timedelta(hours=3))).strftime("%d.%m.%Y %H:%M") + " мск"
    except (ValueError, TypeError, OverflowError):
        return "нет данных"


def render(data, now=None):
    now = now or datetime.now(timezone.utc)
    if not isinstance(data, dict):
        return ('<main id="content" class="waf-page"><h1>Безопасность</h1>'
                '<div class="waf-notice"><strong>Данные временно недоступны</strong>'
                '<p>Не удалось прочитать состояние WAF. Попробуйте обновить страницу.</p></div></main>')
    traffic = data.get("traffic") if isinstance(data.get("traffic"),dict) else {}
    decisions = data.get("decisions") if isinstance(data.get("decisions"),dict) else {}
    countries = data.get("countries") if isinstance(data.get("countries"),dict) else {}
    policy = data.get("policy") if isinstance(data.get("policy"),dict) else {}
    enabled = policy.get("profiles", [])
    enabled = [p for p in enabled if isinstance(p,str) and p in PROFILES] if isinstance(enabled,list) else []
    geo = data.get("geo") if isinstance(data.get("geo"),dict) else {}
    try:
        timestamp = datetime.fromisoformat(data.get("generated_at", ""))
        stale = timestamp.tzinfo is None or not timedelta(0) <= now-timestamp <= timedelta(minutes=5)
    except (ValueError, TypeError, OverflowError):
        stale = True
    ready = geo.get("status") == "available" and data.get("geo_runtime") == "ready"
    release = geo.get("release", "")
    if not isinstance(release,str) or not re.fullmatch(r"20\d\d-(0[1-9]|1[0-2])",release):
        release = "не определён"
    blocks = sum(_count(decisions,key) for key in DECISIONS)
    note = ('<div class="waf-notice warn"><strong>Данные не обновляются</strong><p>Показана последняя доступная сводка.</p></div>' if stale else "")
    if data.get("log_truncated"):
        note += '<div class="waf-notice warn"><strong>Неполная статистика</strong><p>За период получено больше событий, чем можно обработать за один проход.</p></div>'
    if not ready:
        note += '<div class="waf-notice warn"><strong>Ограничение по странам недоступно</strong><p>Проверяем базу геолокации. Неопределённые адреса пропускаются.</p></div>'
    cards = (
        ("Всего запросов", _count(traffic,"total"),"за последние 24 часа"),
        ("Ограничено", blocks,"страны, сканеры, лимиты и OWASP"),
        ("Совпадения OWASP", _count(traffic,"matches"),"наблюдение и блокировка"),
        ("Ошибки сервиса", _count(traffic,"errors"),"за последние 24 часа"),
    )
    items = "".join('<article class="waf-metric"><span>'+html.escape(label)+'</span><strong>'+
                    str(value)+'</strong><small>'+html.escape(detail)+'</small></article>'
                    for label,value,detail in cards)
    reason_rows = "".join('<div class="waf-row"><span>'+html.escape(label)+'</span><b>'+
                          str(_count(decisions,key))+'</b></div>' for key,label in DECISIONS.items())
    valid_countries = [(key,_count(countries,key)) for key in countries
                       if isinstance(key,str) and re.fullmatch(r"[A-Z]{2}",key)]
    valid_countries.sort(key=lambda pair:(-pair[1],pair[0]))
    country_rows = "".join('<div class="waf-row"><span>'+html.escape(COUNTRIES.get(code,code))+'</span><b>'+
                           str(count)+'</b></div>' for code,count in valid_countries[:12]) or '<p class="waf-muted">Пока нет запросов за этот период.</p>'
    modes = "".join('<div class="waf-row"><span>'+html.escape(label)+'</span><b>'+
                    ('Блокировка' if key in enabled else 'Наблюдение')+'</b></div>' for key,label in PROFILES.items())
    geo_status = "Включено · Китай и Украина" if ready else "Ожидает базу"
    return ('<main id="content" class="waf-page"><div class="waf-title"><div>'
            '<p class="eyebrow">Состояние сервиса</p><h1>Безопасность и WAF</h1>'
            '<p class="intro">Запросы, ограничения и состояние правил защиты.</p></div>'
            '<a class="waf-refresh" href="/settings?tab=waf">Обновить</a></div>'
            '<p class="waf-muted">Обновлено '+html.escape(_date(data.get("generated_at")))+' · период 24 часа</p>'+note+
            '<section class="waf-metrics" aria-label="Общая статистика">'+items+'</section>'
            '<div class="waf-grid"><section class="waf-panel"><h2>Причины ограничений</h2>'+reason_rows+'</section>'
            '<section class="waf-panel"><h2>Страны запросов</h2>'+country_rows+
            '<p class="waf-muted">Геолокация приблизительна. Данные <a href="https://db-ip.com">DB-IP</a>.</p></section></div>'
            '<div class="waf-grid"><section class="waf-panel"><h2>Правила OWASP</h2>'
            '<p>Блокировка включается по разделам после периода наблюдения и проверки совпадений.</p>'+modes+'</section>'
            '<section class="waf-panel"><h2>Географические ограничения</h2><p><strong>'+geo_status+
            '</strong></p><p>Версия базы · '+html.escape(release)+'</p>'
            '<p class="waf-muted">Адреса посетителей в статистике не сохраняются. Геобаза обновляется автоматически.</p></section></div>'
            '</main>')
