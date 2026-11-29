"""Schedule controls for the content factory owner dashboard."""

from html import escape
import re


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
            '<p>Время указано по Москве. Создание и публикация проверяются каждые 5 минут, поэтому запуск может задержаться до 5 минут. Новое время публикации применяется к новым задачам. '
            'Если публикация назначена раньше создания контента или на то же время, она запланирована на следующий день.</p>'
            '<button type="submit">Сохранить расписание</button></form></details>')
