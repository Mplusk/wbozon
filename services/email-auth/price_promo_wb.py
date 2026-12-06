"""Read-only WB proposal previews and conservative per-item reconciliation.

The caller supplies a trusted provider reader. Never pass client-supplied
observations in its place: the owner approval flow must re-read before dispatch.
"""

import json
from datetime import datetime

MAX_SAFE_ID = 9007199254740991


def _id(value):
    if type(value) is not int or not 1 <= value <= MAX_SAFE_ID:
        raise ValueError('A positive exact integer ID is required')
    return value


def _response(value):
    if not isinstance(value, dict):
        raise ValueError('Invalid WB response')
    if 'operation_id' in value:
        if value.get('http_status') != 200 or not isinstance(value.get('data'), dict):
            raise ValueError('WB read did not return a confirmed response')
        value = value['data']
    if (value.get('error') is not None and value['error'] is not False) or not isinstance(value.get('data'), dict):
        raise ValueError('Invalid WB response')
    return value['data']


def _single(data, field, key, expected):
    rows = data.get(field)
    if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
        raise ValueError('Missing WB observation')
    matching = [row for row in rows if type(row.get(key)) is int and row[key] == expected]
    if len(matching) != 1:
        raise ValueError('WB observation is missing or ambiguous')
    return matching[0]


def _price_args(nm_id, price, discount):
    item = {'nmID': _id(nm_id)}
    if price is not None:
        if type(price) is not int or not 1 <= price <= 100000000:
            raise ValueError('Price must be a positive whole number')
        item['price'] = price
    if discount is not None:
        if type(discount) is not int or not 0 <= discount <= 100:
            raise ValueError('Discount must be a whole percentage')
        item['discount'] = discount
    if len(item) == 1:
        raise ValueError('Price or discount is required')
    return item


def preview_price_change(*, nm_id, price=None, discount=None, read):
    item = _price_args(nm_id, price, discount)
    values = _response(read('wb_prices_list', {'query': {'filterNmID': nm_id, 'limit': 1}}))
    observed = _single(values, 'listGoods', 'nmID', nm_id)
    if len(values['listGoods']) != 1:
        raise ValueError('WB returned unexpected products for this ID')
    if observed.get('currencyIsoCode4217') != 'RUB':
        raise ValueError('A confirmed RUB currency is required')
    if observed.get('editableSizePrice') is not False:
        raise ValueError('An item with size-specific prices requires a separate check')
    sizes = observed.get('sizes')
    if not isinstance(sizes, list) or not 1 <= len(sizes) <= 1000:
        raise ValueError('Current WB prices are unavailable')
    if type(observed.get('discount')) is not int or not 0 <= observed['discount'] <= 100:
        raise ValueError('Current WB discount is unavailable')
    if any(not isinstance(s, dict) or type(s.get('price')) is not int or s['price'] < 0 for s in sizes):
        raise ValueError('Current WB prices are unavailable')
    return {'marketplace': 'wb', 'action': 'set_price_or_discount', 'preview_only': True,
            'operation_id': 'wb_prices_set', 'input': {'body': {'data': [item]}},
            'current': {'currency': 'RUB', 'discount': observed['discount'],
                        'prices': [s['price'] for s in sizes]}, 'untrusted_data': True,
            'confirmation_required': True, 'requires_fresh_provider_check_before_approval': True,
            'effects': ['WB обрабатывает загрузку асинхронно; применение и карантин проверяются отдельно.']}


def preview_promotion_add(*, promotion_id, nm_id, upload_now, read):
    promotion_id, nm_id = _id(promotion_id), _id(nm_id)
    if type(upload_now) is not bool:
        raise ValueError('upload_now must be explicit')
    detail = _response(read('wb_get_api_calendar_promotions_details', {'query': {'promotionIDs': [promotion_id]}}))
    promotion = _single(detail, 'promotions', 'id', promotion_id)
    if promotion.get('type') != 'regular':
        raise ValueError('Only a confirmed regular promotion is supported')
    periods = [promotion.get('startDateTime'), promotion.get('endDateTime')]
    if any(not isinstance(value, str) or not 1 <= len(value) <= 64 for value in periods):
        raise ValueError('Promotion dates are unavailable')
    try:
        start, end = [datetime.fromisoformat(value.replace('Z', '+00:00')) for value in periods]
    except ValueError:
        raise ValueError('Promotion dates are invalid') from None
    if start.tzinfo is None or end.tzinfo is None or start >= end:
        raise ValueError('Promotion dates are invalid')
    candidates = _response(read('wb_get_api_calendar_promotions_nomenclatures',
        {'query': {'promotionID': promotion_id, 'inAction': False, 'limit': 1000, 'offset': 0}}))
    item = _single(candidates, 'nomenclatures', 'id', nm_id)
    if item.get('inAction') is not False or item.get('currencyCode') != 'RUB':
        raise ValueError('WB did not confirm an eligible RUB item')
    if any(type(item.get(field)) is not int or item[field] < 0 for field in ('price','discount','planPrice','planDiscount')):
        raise ValueError('WB promotional prices or discounts are unavailable')
    if item['discount'] > 100 or item['planDiscount'] > 100:
        raise ValueError('Invalid WB discount')
    return {'marketplace': 'wb', 'action': 'add_to_promotion', 'preview_only': True,
            'operation_id': 'wb_post_api_calendar_promotions_upload',
            'input': {'body': {'data': {'promotionID': promotion_id, 'uploadNow': upload_now, 'nomenclatures': [nm_id]}}},
            'current': {'price': item['price'], 'discount': item['discount'],
                        'plan_price': item['planPrice'], 'plan_discount': item['planDiscount'], 'currency': 'RUB',
                        'promotion_start': periods[0], 'promotion_end': periods[1]},
            'untrusted_data': True,
            'confirmation_required': True, 'requires_fresh_provider_check_before_approval': True,
            'effects': ['Загрузка асинхронна; дата действия и участие товара требуют отдельной проверки.']}


def reconcile_price_item(*, nm_id, upload_id, price=None, discount=None, task, details, current,
                         details_complete=False, current_sizes_complete=False,
                         quarantine=None, quarantine_complete=False):
    expected = _price_args(nm_id, price, discount)
    upload_id = _id(upload_id)
    reasons = []
    def unknown(reason):
        reasons.append(reason)
        return {'nm_id': nm_id, 'upload_id': upload_id, 'status': 'unknown', 'reasons': reasons,
                'read_only': True}
    try:
        task_data = _response(task)
        detail_data = _response(details)
        current_data = _response(current)
        quarantine_data = _response(quarantine)
        if (type(task_data.get('uploadID')) is not int or task_data['uploadID'] != upload_id or
                type(detail_data.get('uploadID')) is not int or detail_data['uploadID'] != upload_id):
            return unknown('upload_id_not_confirmed')
        if task_data.get('status') not in (3, 5, 6):
            return unknown('upload_not_processed')
        if type(task_data.get('overAllGoodsNumber')) is not int or task_data['overAllGoodsNumber'] != 1:
            return unknown('upload_count_incomplete')
        if details_complete is not True or current_sizes_complete is not True or quarantine_complete is not True:
            return unknown('pages_or_sizes_incomplete')
        detail = _single(detail_data, 'historyGoods', 'nmID', nm_id)
        if detail.get('status') == 3:
            if task_data['status'] == 3:
                return unknown('provider_status_conflict')
            return {'nm_id': nm_id, 'upload_id': upload_id, 'status': 'failed',
                    'reason': 'provider_item_error', 'read_only': True}
        if detail.get('status') != 2 or task_data['status'] == 6:
            return unknown('item_status_not_confirmed')
        item = _single(current_data, 'listGoods', 'nmID', nm_id)
        if item.get('currencyIsoCode4217') != 'RUB':
            return unknown('currency_not_confirmed')
        quarantined = quarantine_data.get('quarantineGoods')
        if not isinstance(quarantined, list) or any(not isinstance(x, dict) or type(x.get('nmID')) is not int for x in quarantined):
            return unknown('quarantine_unavailable')
        if any(x['nmID'] == nm_id for x in quarantined):
            return unknown('item_in_quarantine')
        if 'discount' in expected and (type(item.get('discount')) is not int or item['discount'] != expected['discount']):
            return unknown('current_discount_differs')
        if 'price' in expected:
            sizes = item.get('sizes')
            if not isinstance(sizes, list) or not sizes or any(not isinstance(s, dict) or type(s.get('price')) is not int or s['price'] != expected['price'] for s in sizes):
                return unknown('current_size_prices_differ_or_missing')
        return {'nm_id': nm_id, 'upload_id': upload_id, 'status': 'applied',
                'reason': 'provider_item_success_and_current_values_match', 'read_only': True}
    except (ValueError, KeyError, TypeError):
        return unknown('provider_observation_unavailable')


def _read_pages(read, operation, field, query, *, upload_id=None, max_pages=4):
    """Fetch bounded pages through the server reader, requiring a terminal empty page."""
    rows, seen_pages = [], set()
    for offset in range(0, max_pages * 1000, 1000):
        value = _response(read(operation, {'query': {**query, 'limit': 1000, 'offset': offset}}))
        if upload_id is not None and (type(value.get('uploadID')) is not int or value['uploadID'] != upload_id):
            raise ValueError('Upload identity changed')
        page = value.get(field)
        if not isinstance(page, list) or len(page) > 1000 or not all(isinstance(item, dict) for item in page):
            raise ValueError('Invalid provider page')
        if not page:
            return rows
        encoded = json.dumps(page, sort_keys=True, ensure_ascii=True, separators=(',', ':'), allow_nan=False)
        if encoded in seen_pages:
            raise ValueError('Provider returned a repeated page')
        seen_pages.add(encoded)
        rows.extend(page)
    raise ValueError('Provider pagination was not completed')


def _read_failure(nm_id, upload_id, error):
    code = getattr(error, 'code', None)
    gate_reason = getattr(error, 'reason', None)
    delay = getattr(error, 'retry_after_seconds', None)
    throttled = code == 429 or gate_reason in ('busy', 'cooldown', 'retry_time_unknown')
    result = {'nm_id': nm_id, 'upload_id': upload_id,
              'status': 'pending' if throttled else 'unknown',
              'reasons': ['provider_rate_limited' if code == 429 else
                          'local_rate_limit' if throttled else 'provider_read_incomplete_or_unavailable'],
              'read_only': True}
    if type(code) is int and 400 <= code <= 599:
        result['http_status'] = code
    if type(delay) is int and 0 <= delay <= 2147483647:
        result['retry_after_seconds'] = delay
    return result


def verify_price_upload(*, nm_id, upload_id, price=None, discount=None, read):
    """Read and reconcile one approved item; never retry a write on uncertainty."""
    _price_args(nm_id, price, discount)
    upload_id = _id(upload_id)
    try:
        task = read('wb_prices_history_tasks', {'query': {'uploadID': upload_id}})
        details = _read_pages(read, 'wb_get_api_history_goods_task', 'historyGoods',
                              {'uploadID': upload_id}, upload_id=upload_id)
        current = read('wb_prices_list', {'query': {'filterNmID': nm_id, 'limit': 1}})
        current_data = _response(current)
        item = _single(current_data, 'listGoods', 'nmID', nm_id)
        if len(current_data['listGoods']) != 1:
            raise ValueError('Unexpected products in current price response')
        if item.get('editableSizePrice') is True:
            sizes = _read_pages(read, 'wb_get_api_list_goods_size_nm', 'listGoods', {'nmID': nm_id})
            if not sizes or any(s.get('nmID') != nm_id or s.get('currencyIsoCode4217') != 'RUB' for s in sizes):
                raise ValueError('Size prices unavailable')
            current = {'data': {'listGoods': [{**item, 'sizes': sizes}]}}
        elif item.get('editableSizePrice') is not False:
            raise ValueError('Size price mode is unknown')
        quarantine = _read_pages(read, 'wb_get_api_quarantine_goods', 'quarantineGoods', {})
        return reconcile_price_item(nm_id=nm_id, upload_id=upload_id, price=price, discount=discount,
            task=task, details={'data': {'uploadID': upload_id, 'historyGoods': details}}, current=current,
            quarantine={'data': {'quarantineGoods': quarantine}}, details_complete=True,
            current_sizes_complete=True, quarantine_complete=True)
    except Exception as error:
        return _read_failure(nm_id, upload_id, error)


def verify_promotion_upload(*, promotion_id, nm_id, upload_id, read):
    """Confirm processed item and current membership; no implied price result."""
    promotion_id, nm_id, upload_id = _id(promotion_id), _id(nm_id), _id(upload_id)
    unknown = {'nm_id': nm_id, 'upload_id': upload_id, 'status': 'unknown',
               'reasons': ['provider_read_incomplete_or_unavailable'], 'read_only': True}
    try:
        task = _response(read('wb_prices_history_tasks', {'query': {'uploadID': upload_id}}))
        if type(task.get('uploadID')) is not int or task['uploadID'] != upload_id or task.get('status') not in (3, 5, 6):
            return unknown
        if type(task.get('overAllGoodsNumber')) is not int or task['overAllGoodsNumber'] != 1:
            return unknown
        details = _read_pages(read, 'wb_get_api_history_goods_task', 'historyGoods',
                              {'uploadID': upload_id}, upload_id=upload_id)
        item = _single({'items': details}, 'items', 'nmID', nm_id)
        if item.get('status') == 3:
            if task['status'] == 3:
                return unknown
            return {'nm_id': nm_id, 'upload_id': upload_id, 'status': 'failed',
                    'reason': 'provider_item_error', 'read_only': True}
        if item.get('status') != 2 or task['status'] == 6:
            return unknown
        members = _read_pages(read, 'wb_get_api_calendar_promotions_nomenclatures', 'nomenclatures',
                              {'promotionID': promotion_id, 'inAction': True})
        membership = _single({'items': members}, 'items', 'id', nm_id)
        if membership.get('inAction') is not True:
            return unknown
        return {'nm_id': nm_id, 'upload_id': upload_id, 'status': 'applied',
                'reason': 'provider_item_success_and_current_membership',
                'price_application_confirmed': False, 'read_only': True}
    except Exception as error:
        return _read_failure(nm_id, upload_id, error)


def verified_preview(read, *, action, nm_id, price=None, discount=None, promotion_id=None, upload_now=None):
    """Public server adapter; ``read`` must use the currently saved WB key."""
    if action == 'set_price':
        if promotion_id is not None or upload_now is not None:
            raise ValueError('Promotion fields are not supported for price changes')
        result = preview_price_change(nm_id=nm_id, price=price, discount=discount, read=read)
    elif action == 'add_promotion':
        if price is not None or discount is not None or promotion_id is None:
            raise ValueError('Promotion addition requires the explicit promotion only')
        result = preview_promotion_add(promotion_id=promotion_id, nm_id=nm_id, upload_now=upload_now, read=read)
    else:
        raise ValueError('Unsupported WB action')
    result['observations'] = result.pop('current')
    return result


def check_application(read, *, action, nm_id, upload_id, price=None, discount=None, promotion_id=None):
    """Read current WB state without claiming who caused that state."""
    if action == 'set_price':
        if promotion_id is not None:
            raise ValueError('Promotion ID is invalid for a price change')
        result = verify_price_upload(nm_id=nm_id, upload_id=upload_id, price=price, discount=discount, read=read)
    elif action == 'add_promotion':
        if price is not None or discount is not None or promotion_id is None:
            raise ValueError('Invalid promotion verification fields')
        result = verify_promotion_upload(promotion_id=promotion_id, nm_id=nm_id, upload_id=upload_id, read=read)
    else:
        raise ValueError('Unsupported WB action')
    if result['status'] == 'applied':
        result['status'] = 'matches_current'
    result['causality_confirmed'] = False
    return result
