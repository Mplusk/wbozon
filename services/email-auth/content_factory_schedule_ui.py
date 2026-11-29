"""Schedule controls for the content factory owner dashboard."""

from html import escape
import re

WEEKDAYS = ('Пн', 'Вт', 'Ср', 'Чт', 'Пт', 'Сб', 'Вс')
MULTI_PATH = '/settings/content-factory/schedules'


def schedule_fields(form):
    """Decode an entire browser form. The store checks membership and both revisions."""
    revision_keys = ('revision', 'schedule_revision')
    for key in revision_keys:
        if len(form.get(key, [])) != 1 or not re.fullmatch(r'(?:0|[1-9][0-9]{0,15})', form[key][0]):
            raise ValueError('Invalid revision')
    profiles = {}
    for name, values in form.items():
        if name in ('csrf', *revision_keys):
            continue
        match = re.fullmatch(r'(generation_time|publication_time|days|enabled)\.([1-9][0-9]{0,31})', name)
        if not match:
            raise ValueError('Invalid field')
        field, account_id = match.groups()
        profile = profiles.setdefault(account_id, {'instagram_account_id':account_id, 'enabled':False, 'days':[]})
        if field == 'days':
            if len(values) > 7 or len(set(values)) != len(values) or any(not re.fullmatch('[1-7]', v) for v in values):
                raise ValueError('Invalid weekdays')
            profile[field] = sorted(int(v) for v in values)
        elif field == 'enabled':
            if values != ['1']: raise ValueError('Invalid checkbox')
            profile[field] = True
        else:
            if len(values) != 1 or not _time(values[0]): raise ValueError('Invalid time')
            profile[field] = values[0]
    if not profiles or len(profiles) > 100 or any((p['enabled'] and not p['days']) or 'generation_time' not in p or
                                                   'publication_time' not in p for p in profiles.values()):
        raise ValueError('Incomplete profile schedule')
    return int(form['revision'][0]), int(form['schedule_revision'][0]), list(profiles.values())


def render_profiles(state, csrf, *, editable):
    verified = [a for a in state['accounts'] if a['status'] == 'verified']
    active = [a for a in verified if a['enabled']]
    summary = []
    for row in active:
        days = 'Каждый день' if len(row['days']) == 7 else ', '.join(WEEKDAYS[n-1] for n in sorted(row['days']))
        summary.append('<li><strong>@' + escape(row['username']) + '</strong> · ' + days +
                       ' · создание ' + escape(row['generation_time']) + ' · публикация ' + escape(row['publication_time']) + '</li>')
    body = ('<p>Время по Москве.</p><ul>' + ''.join(summary) + '</ul>' if active else
            '<p class="status">Публикации по расписанию приостановлены для всех профилей.</p>')
    if not editable or not csrf or not verified:
        return body + '<p>Редактирование расписаний временно недоступно.</p>'
    body += ('<details class="details"><summary>Выбрать аккаунты и изменить расписание</summary>'
             '<form class="cf-schedules save-form" method="post" action="' + MULTI_PATH + '">'
             '<input type="hidden" name="csrf" value="' + escape(csrf, quote=True) + '">'
             '<input type="hidden" name="revision" value="' + str(state['revision']) + '">'
             '<input type="hidden" name="schedule_revision" value="' + str(state['schedule_revision']) + '">')
    for row in verified:
        ident = escape(row['instagram_account_id'], quote=True)
        handle = escape(row['username'])
        enabled = ' checked' if row['enabled'] else ''
        body += (f'<fieldset><legend>@{handle}</legend><label class="cf-check">'
                 f'<input type="checkbox" name="enabled.{ident}" value="1"{enabled}>Публиковать по расписанию</label>'
                 '<div class="cf-times">')
        for field, label in (('generation_time','Создание контента'), ('publication_time','Публикация')):
            body += (f'<label>{label}<input type="time" name="{field}.{ident}" required '
                     f'value="{escape(row[field], quote=True)}"></label>')
        body += '</div><fieldset class="cf-days"><legend>Дни публикации</legend>'
        for n, day in enumerate(WEEKDAYS, 1):
            checked = ' checked' if n in row['days'] else ''
            body += f'<label class="cf-check"><input type="checkbox" name="days.{ident}" value="{n}"{checked}>{day}</label>'
        body += '</fieldset></fieldset>'
    return (body + '<p>Укажите день выхода публикации. Если время создания совпадает со временем публикации или позже него, '
            'конвейер начнёт работу накануне. Для каждого включённого профиля создаётся отдельный материал за счёт общего бюджета. '
            'Задания на одно время обрабатываются по очереди и могут выйти позже.</p>'
            '<p>Изменения действуют для новых заданий. Чтобы приостановить профиль, снимите галочку «Публиковать по расписанию».</p>'
            '<button type="submit">Сохранить расписания</button></form></details>')


def _time(value):
    return value if isinstance(value, str) and re.fullmatch(r'(?:[01]\d|2[0-3]):[0-5]\d', value) else ''


def render(schedule, csrf, *, ready=False):
    """Render a schedule editor only when its application endpoint is available."""
    schedule = schedule if isinstance(schedule, dict) else {}
    revision = schedule.get('revision')
    if not ready or not isinstance(csrf, str) or not csrf or type(revision) is not int or revision < 0:
        return ('<button type="button" disabled>Изменить расписание</button>'
                '<p>Изменение расписания пока не подключено.</p>')
    generation = _time(schedule.get('generation_time'))
    publication = _time(schedule.get('publication_time'))
    return ('<details class="details"><summary>Изменить расписание</summary>'
            '<form class="save-form" method="post" action="/settings/content-factory/schedule">'
            '<input type="hidden" name="csrf" value="' + escape(csrf, quote=True) + '">'
            '<input type="hidden" name="revision" value="' + str(revision) + '">'
            '<label for="schedule-generation">Создание контента</label>'
            '<input type="time" id="schedule-generation" name="generation_time" value="' + generation + '" required>'
            '<label for="schedule-publication">Публикация</label>'
            '<input type="time" id="schedule-publication" name="publication_time" value="' + publication + '" required>'
            '<p>Время указано по Москве. Пока конвейер работает, создание и публикация проверяются каждые 5 минут. '
            'Генерация и обработка материалов могут занять больше времени, поэтому публикация может выйти позже выбранного времени. '
            'Если конвейер недоступен во время проверки, запуск может быть пропущен. Новое время публикации применяется к новым задачам. '
            'Если публикация назначена раньше создания контента или на то же время, она запланирована на следующий день. '
            'Публикация должна быть позже ближайшей проверки создания контента: например, при создании в 10:01 укажите публикацию не раньше 10:06.</p>'
            '<button type="submit">Сохранить расписание</button></form></details>')
