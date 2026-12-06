"""Pure, fail-closed previews for Ozon price and promotion proposals.

No provider requests or writes occur here. Observations must be obtained from
Ozon by the caller and checked again immediately before owner approval.
"""
from decimal import Decimal, InvalidOperation
import re


MAX_SAFE_ID = 9007199254740991
PROMO_TYPES = frozenset(('promo_code', 'elastic_boosting', 'stock_discount', 'other'))


def _id(value):
    # Ozon's update method expects JSON integers. Keep them exact in JS clients.
    if type(value) is int:
        number = value
    elif isinstance(value, str) and re.fullmatch(r'[1-9][0-9]{0,15}', value):
        number = int(value)
    else:
        raise ValueError('A positive explicit identifier is required')
    if not 0 < number <= MAX_SAFE_ID:
        raise ValueError('Identifier is outside the exact JSON integer range')
    return number


def _money(value):
    # Decimal strings avoid both floating point loss and exponent notation.
    if not isinstance(value, str) or not re.fullmatch(r'(?:0|[1-9][0-9]{0,11})(?:\.[0-9]{1,2})?', value):
        raise ValueError('Price must be a positive decimal string with at most two fractional digits')
    try:
        amount = Decimal(value)
    except InvalidOperation:
        raise ValueError('Invalid price') from None
    if amount <= 0:
        raise ValueError('Price must be positive')
    return amount


def _currency(value):
    if value != 'RUB':
        raise ValueError('An explicit RUB currency is required')
    return value


def _preview(operation, body, effects, *, action, observations=None):
    return {
        'marketplace': 'ozon',
        'action': action,
        'preview_only': True,
        'operation_id': operation,
        'input': {'body': body},
        'observations': observations or {},
        'effects': effects,
        'impact_complete': False,
        'impact_reason': 'Другие акции и разделы Ozon могут быть затронуты; полный список не проверен.',
        'confirmation_required': True,
        'requires_fresh_provider_check_before_approval': True,
        'submission': 'Создайте заявку через market_api_propose и подтвердите её в кабинете; затем проверьте результат у Ozon.',
    }


def preview_price_change(*, product_id, price, currency):
    """Prepare one seller-price proposal; no minimum/old price is set."""
    product = _id(product_id)
    _money(price)
    _currency(currency)
    return _preview('ozon_prices_update', {'prices': [{'product_id': product,
                    'price': price, 'currency_code': currency}]},
        ['Изменится цена продавца выбранного товара.',
         'Проверьте правила ценообразования и участие товара в акциях; влияние на покупательскую цену не гарантировано.'],
        action='set_seller_price')


def preview_promotion_change(*, action, action_id, product_id, promotion_type,
                             price=None, currency=None, max_action_price=None):
    """Prepare an explicit add/remove proposal with a checked price threshold.

    max_action_price is an observation supplied by the caller, not proof of
    current Ozon state. Absence, invalidity or a conflicting price fails closed.
    """
    if action not in ('add', 'remove') or promotion_type not in PROMO_TYPES:
        raise ValueError('Explicit supported action and promotion type are required')
    promotion, product = _id(action_id), _id(product_id)
    if action == 'remove' and promotion_type == 'promo_code':
        if price is not None or currency is not None or max_action_price is not None:
            raise ValueError('Promo-code removal does not take price fields')
        return _preview('ozon_actions_products_deactivate_v2',
            {'action_id': promotion, 'product_ids': [str(product)]},
            ['Запросит исключение товара из указанной акции типа «Промокоды».'],
            action='remove_from_promotion', observations={'promotion_type': promotion_type})
    if action == 'remove' and promotion_type not in ('elastic_boosting', 'stock_discount'):
        raise ValueError('Removal is not supported for this promotion type')
    amount, threshold = _money(price), _money(max_action_price)
    _currency(currency)
    if (action == 'add' and amount > threshold) or (action == 'remove' and amount <= threshold):
        raise ValueError('Price conflicts with the requested action and observed promotion threshold')
    body = {'action_id': promotion, 'products': [{'product_id': product,
            'action_price': {'amount': price, 'currency': currency}}]}
    return _preview('ozon_actions_products_update', body,
        ['Переданная предельная цена может обновиться в других акциях и разделах Ozon.',
         'Изменение порога может изменить участие товара в других акциях; полный перечень не установлен.',
         'Подтверждение заявки не означает, что Ozon применил изменение для товара.'],
        action='add_to_promotion' if action == 'add' else 'remove_from_promotion',
        observations={'promotion_type': promotion_type, 'observed_max_action_price': max_action_price,
                      'currency': currency, 'source': 'передано вызывающей стороной; требуется свежая проверка Ozon'})


def _read_data(read, operation, body=None):
    response = read(operation, {} if body is None else {'body': body})
    if not isinstance(response, dict) or response.get('http_status') != 200 or not isinstance(response.get('data'), dict):
        raise ValueError('Ozon provider data could not be verified')
    return response['data']


def _find_product(read, operation, action_id, product_id, *, allow_missing=False):
    cursor, seen, found, identities = '', set(), [], set()
    expected_total, reliable_total = None, True
    for _ in range(20):
        body = {'action_id': action_id, 'limit': 100}
        if cursor:
            body['last_id'] = cursor
        data = _read_data(read, operation, body)
        products = data.get('products')
        if not isinstance(products, list) or any(not isinstance(p, dict) for p in products):
            raise ValueError('Incomplete Ozon promotion page')
        if 'total' not in data:
            reliable_total = False
        else:
            total = data['total']
            if type(total) is not int or total < 0 or (expected_total is not None and total != expected_total):
                raise ValueError('Ozon promotion total is invalid or changed')
            expected_total = total
        for item in products:
            identity = _id(item.get('id'))
            if identity in identities:
                raise ValueError('Duplicate product in Ozon promotion pages')
            identities.add(identity)
            if identity == product_id:
                found.append(item)
        if len(found) > 1:
            raise ValueError('Ambiguous product in Ozon promotion')
        if 'last_id' not in data or not isinstance(data['last_id'], str):
            raise ValueError('Ozon promotion page does not include a valid cursor')
        cursor = data['last_id']
        if len(cursor) > 512:
            raise ValueError('Invalid Ozon promotion cursor')
        repeated = cursor != '' and cursor in seen
        if repeated and (products or not reliable_total or expected_total is None or expected_total != len(identities)):
            raise ValueError('Invalid Ozon promotion cursor')
        if cursor == '' or repeated:
            if reliable_total and expected_total is not None and expected_total != len(identities):
                raise ValueError('Ozon promotion total does not match observed products')
            if not found and allow_missing:
                return None
            if len(found) != 1:
                raise ValueError('Product not found in Ozon promotion data')
            return found[0]
        seen.add(cursor)
    raise ValueError('Ozon promotion page limit reached')


def verified_preview(read, *, action, product_id, price=None, currency=None, action_id=None):
    """Use fresh provider reads to prepare a proposal, without submitting it.

    `read` must call the authenticated, uncached Ozon catalogue reader. The
    caller must run this again before approval and compare all material facts.
    """
    product = _id(product_id)
    data = _read_data(read, 'ozon_prices_get',
                      {'filter': {'product_id': [str(product)], 'visibility': 'ALL'}, 'limit': 1})
    items = data.get('items')
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or str(items[0].get('product_id')) != str(product):
        raise ValueError('Product identity could not be verified with Ozon')
    price_data = items[0].get('price')
    if not isinstance(price_data, dict) or price_data.get('currency_code') != 'RUB' or price_data.get('price') is None:
        raise ValueError('Current Ozon seller price or currency is unavailable')
    if action == 'set_seller_price':
        if action_id is not None:
            raise ValueError('Unexpected promotion identifier')
        preview = preview_price_change(product_id=product, price=price, currency=currency)
    elif action in ('add', 'remove'):
        promotion = _id(action_id)
        actions = _read_data(read, 'ozon_get_available_promotions').get('result')
        if not isinstance(actions, list):
            raise ValueError('Ozon promotion list is unavailable')
        matches = [a for a in actions if isinstance(a, dict) and str(a.get('id')) == str(promotion)]
        if len(matches) != 1:
            raise ValueError('Promotion is missing or ambiguous')
        if matches[0].get('freeze_date'):
            raise ValueError('Promotion freeze date is set; its current restriction has not been verified')
        voucher = matches[0].get('is_voucher_action')
        if type(voucher) is not bool:
            raise ValueError('Promotion type is not confirmed by Ozon')
        if action == 'remove':
            if price is not None or currency is not None:
                raise ValueError('Promo-code removal does not take price fields')
            if not voucher:
                raise ValueError('Removal for this Ozon promotion type is not verified')
            _find_product(read, 'ozon_actions_products_v2', promotion, product)
            preview = preview_promotion_change(action='remove', action_id=promotion, product_id=product,
                                               promotion_type='promo_code')
        else:
            item = _find_product(read, 'ozon_actions_candidates_v2', promotion, product)
            threshold = item.get('max_action_price')
            if not isinstance(threshold, dict) or threshold.get('currency') != currency:
                raise ValueError('Ozon promotion threshold or currency is unavailable')
            preview = preview_promotion_change(action='add', action_id=promotion, product_id=product,
                promotion_type='promo_code' if voucher else 'other', price=price, currency=currency,
                max_action_price=threshold.get('amount'))
    else:
        raise ValueError('Unsupported Ozon action')
    preview['observations']['current_seller_price'] = price_data['price']
    preview['observations']['current_min_price'] = price_data.get('min_price')
    preview['observations']['price_currency'] = price_data['currency_code']
    preview['observations']['source'] = 'Ozon Seller API; повторите чтение перед подтверждением'
    preview['provider_state_verified_at_preview'] = True
    return preview


def check_application(read, *, action, product_id, price=None, currency=None, action_id=None):
    """Check current Ozon state, without attributing it to a particular request."""
    product = _id(product_id)
    data = _read_data(read, 'ozon_prices_get',
                      {'filter': {'product_id': [str(product)], 'visibility': 'ALL'}, 'limit': 1})
    items = data.get('items')
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or str(items[0].get('product_id')) != str(product):
        raise ValueError('Current product could not be verified')
    details = items[0].get('price')
    if not isinstance(details, dict) or details.get('currency_code') != 'RUB':
        raise ValueError('Current currency could not be verified')
    if action == 'set_seller_price':
        _currency(currency)
        observed = details.get('price')
        if type(observed) not in (int, float, str):
            raise ValueError('Current seller price unavailable')
        matches = _money(str(observed)) == _money(price)
    elif action in ('add', 'remove'):
        promotion = _id(action_id)
        item = _find_product(read, 'ozon_actions_products_v2', promotion, product, allow_missing=True)
        if action == 'remove':
            matches = item is None
        elif item is None:
            matches = False
        else:
            current = item.get('action_price')
            if not isinstance(current, dict) or current.get('currency') != currency:
                raise ValueError('Current promotion price unavailable')
            matches = _money(current.get('amount')) == _money(price)
    else:
        raise ValueError('Unsupported action')
    return {'status': 'matches_current' if matches else 'pending', 'causality_confirmed': False,
            'read_only': True, 'reason': 'current_state_matches' if matches else 'current_state_differs'}
