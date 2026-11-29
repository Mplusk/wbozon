"""Owner's Instagram destinations. All forms post to the authenticated portal."""
from html import escape


def render(state, csrf, *, editable=False, per_profile=False):
    if not state or not state.get('accounts'):
        return '<p class="status">Не удалось загрузить подключения Instagram.</p>'
    selected = state['selected_account_id']
    revision = str(state['revision'])
    editable = bool(editable and csrf)

    def form(action, account_id, label):
        return (f'<form method="post" action="/settings/content-factory/accounts/{action}">'
                f'<input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">'
                f'<input type="hidden" name="revision" value="{escape(revision, quote=True)}">'
                f'<input type="hidden" name="account_id" value="{escape(account_id, quote=True)}">'
                f'<button type="submit">{label}</button></form>')

    labels = {'verified': 'Подключён', 'pending': 'Ожидает проверки Meta',
              'denied': 'Meta отклонила доступ', 'error': 'Не удалось проверить подключение'}
    rows = []
    pending = False
    for account in state['accounts']:
        account_id = account['instagram_account_id']
        status = account['status']
        pending |= status == 'pending'
        title = '@' + account['username'] if account['username'] else 'ID ' + account_id
        current = account_id == selected
        label = ('Для ручного запуска' if per_profile else 'Для новых публикаций') if current else labels[status]
        row = f'<li><strong>{escape(title)}</strong> · {label}'
        if editable and not current:
            if status == 'verified':
                row += form('select', account_id, 'Выбрать для ручного запуска' if per_profile else 'Выбрать для новых публикаций')
            if status in ('denied', 'error'):
                row += form('add', account_id, 'Проверить снова')
            if not per_profile or not account.get('enabled'):
                row += ('<details><summary>Удалить из кабинета</summary><p>Уже поставленные в очередь '
                        'публикации сохранят свой аккаунт.</p>' + form('remove', account_id, 'Подтвердить удаление') + '</details>')
        rows.append(row + '</li>')
    result = '<ul>' + ''.join(rows) + '</ul>'
    if not editable:
        return result + '<p>Управление подключениями временно недоступно.</p>'
    result += ('<p>Профили для автоматических публикаций выбираются в разделе <a href="#schedules">«Расписание»</a>.</p>'
               if per_profile else '<p>Новые задания используют один выбранный профиль. Уже созданные задания сохраняют свой аккаунт.</p>')
    result += ('<details><summary>Добавить аккаунт Instagram</summary>'
               '<p>В Meta Business Suite предоставьте приложению Sidzen Content Factory доступ к профессиональному профилю. '
               'Скопируйте его числовой Instagram Account ID из настроек бизнес-портфолио, раздел «Аккаунты Instagram».</p>'
               '<form class="save-form" method="post" action="/settings/content-factory/accounts/add">'
               f'<input type="hidden" name="csrf" value="{escape(csrf, quote=True)}">'
               f'<input type="hidden" name="revision" value="{escape(revision, quote=True)}">'
               '<label for="cf-instagram-id">Instagram Account ID</label>'
               '<input id="cf-instagram-id" name="account_id" type="text" inputmode="numeric" '
               'pattern="[1-9][0-9]{0,31}" maxlength="32" required>'
               '<button type="submit">Добавить и проверить</button></form></details>')
    if pending:
        result += ('<p>Конвейер проверяет по одному подключению каждые 5 минут. '
                   '<a href="/settings?tab=content-factory#instagram">Обновить статус</a></p>')
    return result
