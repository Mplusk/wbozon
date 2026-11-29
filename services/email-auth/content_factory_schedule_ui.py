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
            '<p>Время указано по Москве. Пока конвейер работает, создание и публикация проверяются каждые 5 минут. '
            'Генерация и обработка материалов могут занять больше времени, поэтому публикация может выйти позже выбранного времени. '
            'Если конвейер недоступен во время проверки, запуск может быть пропущен. Новое время публикации применяется к новым задачам. '
            'Если публикация назначена раньше создания контента или на то же время, она запланирована на следующий день. '
            'Публикация должна быть позже ближайшей проверки создания контента: например, при создании в 10:01 укажите публикацию не раньше 10:06.</p>'
            '<button type="submit">Сохранить расписание</button></form></details>')
