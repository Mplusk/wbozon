"""Read-only, accessible visualisation of content-factory results."""
from collections import Counter
from datetime import datetime
from html import escape
import json
import re
from zoneinfo import ZoneInfo


def _e(value):
    return escape(str(value), quote=True)


def _date(value):
    try:
        instant = datetime.fromisoformat(value.replace('Z', '+00:00'))
        if instant.tzinfo is None or instant.utcoffset() is None:
            return None
        return instant.astimezone(ZoneInfo('Europe/Moscow')).date()
    except (AttributeError, TypeError, ValueError, OverflowError):
        return None


def _chart(title, points):
    """Draw observed values and retain a text table for assistive technologies."""
    maximum = max((value for _, value in points), default=0)
    bars = []
    rows = []
    width = max(480, len(points) * 56)
    step = width / max(len(points), 1)
    for index, (day, value) in enumerate(points):
        height = 0 if maximum == 0 else max(2, round(125 * value / maximum))
        x = round(index * step + step / 2 - 12, 1)
        bars.append(f'<rect x="{x}" y="{145-height}" width="24" height="{height}" rx="3"/>')
        bars.append(f'<text x="{round(x+12,1)}" y="164" text-anchor="middle">{day.strftime("%d.%m")}</text>')
        bars.append(f'<text x="{round(x+12,1)}" y="{max(12,138-height)}" text-anchor="middle">{value}</text>')
        rows.append(f'<tr><th scope="row">{day.strftime("%d.%m.%Y")}</th><td>{value}</td></tr>')
    return ('<section class="cf-analytics-chart"><h3>' + _e(title) + '</h3>'
            '<div class="cf-analytics-scroll"><svg role="img" aria-label="' + _e(title) +
            f'" viewBox="0 0 {width} 175" xmlns="http://www.w3.org/2000/svg">' +
            ''.join(bars) + '</svg></div><details><summary>Показать значения</summary>'
            '<table><thead><tr><th>Дата</th><th>Количество</th></tr></thead><tbody>' +
            ''.join(rows) + '</tbody></table></details></section>')


def render(data, selected='all'):
    """Render data supplied by the server, treating missing observations as unavailable."""
    data = data if isinstance(data, dict) else {}
    accounts = data.get('accounts')
    accounts = [row for row in accounts if isinstance(row, dict) and
                isinstance(row.get('id'), str) and re.fullmatch(r'[1-9][0-9]{0,31}', row['id']) and
                isinstance(row.get('username'), str)] if isinstance(accounts, list) else []
    selected = selected if selected == 'all' or any(row['id'] == selected for row in accounts) else 'all'
    options = ['<option value="all"' + (' selected' if selected == 'all' else '') + '>Все аккаунты</option>']
    for account in accounts:
        label = '@' + account['username'] if account['username'] else 'ID ' + account['id']
        options.append('<option value="' + _e(account['id']) + '"' +
                       (' selected' if selected == account['id'] else '') + '>' + _e(label) + '</option>')
    result = ('<div class="cf-analytics"><form method="get" action="/settings#analytics" class="cf-analytics-filter">'
              '<input type="hidden" name="tab" value="content-factory"><label>Аккаунт Instagram'
              '<select name="instagram_account">' + ''.join(options) +
              '</select></label><button type="submit">Показать</button></form>')
    publications = data.get('publications')
    status = data.get('publications_status', 'unavailable')
    if status != 'available' or not isinstance(publications, list):
        result += '<p class="status">Данные о публикациях недоступны.</p>'
    else:
        known_accounts = {row['id'] for row in accounts}
        observed = []
        for row in publications:
            if not isinstance(row, dict) or row.get('account_id') not in known_accounts:
                continue
            if selected != 'all' and row['account_id'] != selected:
                continue
            day = _date(row.get('published_at'))
            if day is not None:
                observed.append((day, row.get('media_type')))
        if observed:
            by_day = Counter(day for day, _ in observed)
            result += ('<p>Публикаций в загруженной очереди: <strong>' + str(len(observed)) + '</strong>.</p>' +
                       _chart('Публикации по датам', sorted(by_day.items())[-14:]))
            if len(by_day) > 14:
                result += '<p>На графике показаны 14 последних дат публикаций из загруженной очереди.</p>'
        else:
            result += '<p class="status">В загруженных записях нет опубликованных материалов с известной датой.</p>'
        if data.get('has_more') is True:
            result += '<p>Показана часть очереди. Более ранние публикации не включены.</p>'
    insights = data.get('insights')
    insights_accounts = insights.get('accounts') if isinstance(insights, dict) else None
    if not isinstance(insights_accounts, list):
        result += '<p class="status">Просмотры и охват недоступны. Подключите источник статистики Instagram.</p>'
    else:
        if not accounts:
            result += '<p class="status">Для просмотра статистики добавьте аккаунт Instagram.</p>'
        for account in accounts:
            if selected != 'all' and selected != account['id']:
                continue
            entries = [entry for entry in insights_accounts if isinstance(entry, dict) and
                       entry.get('instagram_account_id') == account['id']]
            entry = entries[0] if len(entries) == 1 else None
            handle = '@' + account['username'] if account['username'] else 'ID ' + account['id']
            result += '<section class="cf-analytics-insights"><h3>' + _e(handle) + '</h3>'
            if not entry:
                result += '<p class="status">Просмотры и охват недоступны.</p></section>'
                continue
            if entry.get('stale') is True:
                result += '<p class="status">Данные давно не обновлялись. Проверьте подключение Meta.</p>'
            sampled = entry.get('sampled_at')
            try:
                observed = datetime.fromisoformat(sampled.replace('Z', '+00:00'))
                if observed.tzinfo is not None and observed.utcoffset() is not None:
                    result += '<p>Данные Meta получены ' + observed.astimezone(ZoneInfo('Europe/Moscow')).strftime('%d.%m.%Y %H:%M МСК') + '.</p>'
            except (AttributeError, TypeError, ValueError, OverflowError):
                pass
            since, until = _date(entry.get('since')), _date(entry.get('until'))
            views = entry.get('views_total')
            if entry.get('views_status') == 'ok' and type(views) is int and views >= 0 and since and until:
                result += ('<p>Просмотры за период ' + since.strftime('%d.%m.%Y') + ' – ' +
                           until.strftime('%d.%m.%Y') + ': <strong>' + str(views) + '</strong>.</p>')
            else:
                result += '<p>Просмотры за период недоступны.</p>'
            points = []
            reach_days = []
            raw = entry.get('reach_days_json')
            if entry.get('reach_status') == 'ok' and isinstance(raw, str) and len(raw) <= 16384:
                try:
                    reach_days = json.loads(raw)
                except (ValueError, TypeError):
                    pass
            for row in reach_days if isinstance(reach_days, list) else []:
                if not isinstance(row, dict):
                    continue
                day, value = _date(row.get('end_time')), row.get('value')
                if day is not None and type(value) is int and value >= 0:
                    points.append((day, value))
            if points:
                result += _chart('Охват за сутки', sorted(points)[-14:])
                result += '<p>На оси дат указано окончание суточного интервала Meta по Москве.</p>'
            else:
                result += '<p>Дневной охват недоступен.</p>'
            result += '</section>'
    return result + '<p>Переходы и заказы требуют подключения отдельных источников аналитики.</p></div>'
