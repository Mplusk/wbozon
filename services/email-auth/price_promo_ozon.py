"""Pure, fail-closed previews for Ozon price and promotion proposals.

No provider requests or writes occur here. Observations must be obtained from
Ozon by the caller and checked again immediately before owner approval.
"""
from decimal import Decimal, InvalidOperation
from datetime import datetime, timezone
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


def _timer(read, product_id):
    data=_read_data(read,'ozon_post_v1_product_action_timer_status',{'product_ids':[str(product_id)]})
    rows=data.get('statuses')
    if (not isinstance(rows,list) or len(rows)!=1 or str(rows[0].get('product_id'))!=str(product_id)
            or type(rows[0].get('min_price_for_auto_actions_enabled')) is not bool):
        raise ValueError('Minimum-price timer is unavailable')
    expiry=rows[0].get('expired_at')
    if not isinstance(expiry,str):
        raise ValueError('Minimum-price expiration is unavailable')
    try:
        parsed=datetime.fromisoformat(expiry.replace('Z','+00:00'))
    except ValueError:
        raise ValueError('Invalid minimum-price expiration') from None
    if parsed.utcoffset() is None:
        raise ValueError('Minimum-price expiration has no timezone')
    return {'expired_at':expiry,'min_price_for_auto_actions_enabled':rows[0]['min_price_for_auto_actions_enabled']}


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


def _find_auto(read, operation, action_id, auto_add_date, product_id, *, allow_missing=False):
    offset, seen, found, total = 0, set(), [], None
    id_field = 'id' if operation.endswith('_candidates') else 'product_id'
    for _ in range(20):
        data=_read_data(read,operation,{'action_id':action_id,'auto_add_date':auto_add_date,
                                        'limit':100,'offset':offset})
        items, count=data.get('products'),data.get('total')
        if (not isinstance(items,list) or len(items)>100 or type(count) is not int or count<0 or
                (total is not None and count!=total)):
            raise ValueError('Incomplete scheduled-promotion page')
        total=count
        for item in items:
            ident=_id(item.get(id_field)) if isinstance(item,dict) else None
            if ident is None or ident in seen:
                raise ValueError('Duplicate scheduled-promotion product')
            seen.add(ident)
            if ident==product_id:
                found.append(item)
        offset+=len(items)
        if offset>total:
            raise ValueError('Scheduled-promotion total changed')
        if offset==total:
            if not found and allow_missing:
                return None
            if len(found)!=1:
                raise ValueError('Scheduled-promotion product not found')
            return found[0]
        if not items:
            raise ValueError('Scheduled-promotion scan ended early')
    raise ValueError('Scheduled-promotion page limit reached')


def verified_preview(read, *, action, product_id, price=None, currency=None, action_id=None,
                     auto_add_date=None, require_identity=False, allow_threshold_removal=False,
                     allow_timer=False, allow_auto_schedule=False):
    """Use fresh provider reads to prepare a proposal, without submitting it.

    `read` must call the authenticated, uncached Ozon catalogue reader. The
    caller must run this again before approval and compare all material facts.
    """
    product = _id(product_id)
    target = None
    if require_identity:
        import ozon_details
        raw = _read_data(read, 'ozon_product_info_list', {'product_id':[str(product)]})
        exact = ozon_details._products({'product_ids':[str(product)]},raw,None)
        if (len(exact['items'])!=1 or exact['conflicts'] or exact['unmatched_row_indices'] or
                exact.get('unmatched_identifiers') or exact['items'][0].get('incomplete_fields')):
            raise ValueError('Ozon product identity could not be verified')
        card=exact['items'][0]
        target={'product_id':card['product_id'],'offer_id':card['offer_id'],
                'sku_candidates':card['sku_candidates']}
    data = _read_data(read, 'ozon_prices_get',
                      {'filter': {'product_id': [str(product)], 'visibility': 'ALL'}, 'limit': 1})
    items = data.get('items')
    if not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict) or str(items[0].get('product_id')) != str(product):
        raise ValueError('Product identity could not be verified with Ozon')
    price_data = items[0].get('price')
    if not isinstance(price_data, dict) or price_data.get('currency_code') != 'RUB' or price_data.get('price') is None:
        raise ValueError('Current Ozon seller price or currency is unavailable')
    if action == 'set_seller_price':
        if action_id is not None or auto_add_date is not None:
            raise ValueError('Unexpected promotion identifier')
        preview = preview_price_change(product_id=product, price=price, currency=currency)
    elif action=='extend_min_price_timer':
        if not allow_timer or any(value is not None for value in (price,currency,action_id,auto_add_date)):
            raise ValueError('Separate price permission and an exact product are required')
        before=_timer(read,product)
        preview=_preview('ozon_update_price_relevance_timer',{'product_ids':[str(product)]},
            ['Ozon получит запрос продлить действие учёта минимальной цены для этого товара.',
             'Фактический срок и настройку нужно проверить после обработки.'],
            action='extend_min_price_timer',observations={'timer_before':before})
    elif action in ('schedule_auto_add','schedule_auto_remove'):
        if not allow_auto_schedule or not isinstance(auto_add_date,str):
            raise ValueError('Separate price permission and a scheduled date are required')
        try:
            scheduled=datetime.fromisoformat(auto_add_date.replace('Z','+00:00'))
        except ValueError:
            raise ValueError('Invalid scheduled date') from None
        if scheduled.utcoffset() is None or scheduled<=datetime.now(timezone.utc):
            raise ValueError('Scheduled date must be in the future')
        promotion=_id(action_id)
        actions=_read_data(read,'ozon_get_available_promotions').get('result')
        if not isinstance(actions,list):
            raise ValueError('Ozon promotion list is unavailable')
        matches=[x for x in actions if isinstance(x,dict) and str(x.get('id'))==str(promotion)]
        if len(matches)!=1 or auto_add_date not in (matches[0].get('auto_add_dates') or []):
            raise ValueError('Ozon did not confirm this scheduled date')
        if matches[0].get('freeze_date'):
            raise ValueError('Promotion freeze date is set')
        if action=='schedule_auto_remove':
            if price is not None or currency is not None:
                raise ValueError('Removing a scheduled item does not take a price')
            old=_find_auto(read,'ozon_post_v2_actions_auto_add_products_list',promotion,auto_add_date,product)
            body={'action_id':promotion,'auto_add_date':auto_add_date,'product_ids':[str(product)]}
            preview=_preview('ozon_post_v2_actions_auto_add_products_delete',body,
                ['Запланированное участие будет удалено. Уже действующее участие нужно проверить отдельно.'],
                action=action,observations={'scheduled_product':old,'scheduled_date':auto_add_date})
        else:
            candidate=_find_auto(read,'ozon_post_v2_actions_auto_add_products_candidates',
                                 promotion,auto_add_date,product)
            active=_find_product(read,'ozon_actions_candidates_v2',promotion,product)
            threshold=active.get('max_action_price')
            if not isinstance(threshold,dict) or threshold.get('currency')!=currency:
                raise ValueError('Promotion threshold or currency is unavailable')
            amount,maximum=_money(price),_money(threshold.get('amount'))
            _currency(currency)
            if amount>maximum:
                raise ValueError('Price exceeds the confirmed promotion threshold')
            body={'action_id':promotion,'auto_add_date':auto_add_date,'products':[
                  {'id':product,'action_price':{'amount':price,'currency':currency}}]}
            preview=_preview('ozon_post_v2_actions_auto_add_products_update',body,
                ['В указанную дату Ozon может изменить единую предельную цену и участие товара в других акциях.',
                 'Это запланированное действие, а не подтверждение фактической цены.'],
                action=action,observations={'candidate':candidate,'scheduled_date':auto_add_date,
                                            'observed_max_action_price':threshold})
    elif action in ('add', 'remove'):
        if auto_add_date is not None:
            raise ValueError('Unexpected scheduled date')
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
            kind={'ELASTIC_BOOSTING':'elastic_boosting','STOCK_DISCOUNT':'stock_discount'}.get(matches[0].get('action_type'))
            if not voucher and (not kind or not allow_threshold_removal):
                raise ValueError('Removal type cannot be verified')
            item = _find_product(read, 'ozon_actions_products_v2', promotion, product)
            if voucher:
                if price is not None or currency is not None:
                    raise ValueError('Promo-code removal does not take price fields')
                preview = preview_promotion_change(action='remove', action_id=promotion, product_id=product,
                                                   promotion_type='promo_code')
            else:
                threshold=item.get('max_action_price')
                if not kind or not isinstance(threshold,dict) or threshold.get('currency')!=currency:
                    raise ValueError('Removal type or threshold cannot be verified')
                preview = preview_promotion_change(action='remove',action_id=promotion,product_id=product,
                    promotion_type=kind,price=price,currency=currency,max_action_price=threshold.get('amount'))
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
    preview['targets'] = [target] if target else [{'product_id':str(product),'offer_id':None,'sku_candidates':None}]
    preview['profit_model'] = {'status':'unknown','minimum_profitable_price':None,
                               'reason':'costs_and_tax_not_confirmed'}
    preview['automatic_change'] = False
    preview['observations']['source'] = 'Ozon Seller API; повторите чтение перед подтверждением'
    preview['provider_state_verified_at_preview'] = True
    return preview


def check_application(read, *, action, product_id, price=None, currency=None, action_id=None,
                      auto_add_date=None, timer_before=None):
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
    if action == 'extend_min_price_timer':
        if not isinstance(timer_before,dict):
            raise ValueError('Original timer is unavailable')
        after=_timer(read,product)
        try:
            previous=datetime.fromisoformat(timer_before['expired_at'].replace('Z','+00:00'))
            current=datetime.fromisoformat(after['expired_at'].replace('Z','+00:00'))
        except (KeyError,ValueError,TypeError):
            raise ValueError('Timer comparison is unavailable') from None
        matches=current>previous and after['min_price_for_auto_actions_enabled'] is True
    elif action == 'set_seller_price':
        _currency(currency)
        observed = details.get('price')
        if type(observed) not in (int, float, str):
            raise ValueError('Current seller price unavailable')
        matches = _money(str(observed)) == _money(price)
    elif action in ('schedule_auto_add','schedule_auto_remove'):
        promotion=_id(action_id)
        item=_find_auto(read,'ozon_post_v2_actions_auto_add_products_list',
                        promotion,auto_add_date,product,allow_missing=True)
        if action=='schedule_auto_remove':
            matches=item is None
        elif not item:
            matches=False
        else:
            scheduled=item.get('action_price_to_auto_add')
            if not isinstance(scheduled,dict) or scheduled.get('currency')!=currency:
                raise ValueError('Scheduled price is unavailable')
            matches=_money(scheduled.get('amount'))==_money(price)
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
            'read_only': True, 'reason': 'current_state_matches' if matches else 'current_state_differs',
            **({'timer_after':after} if action=='extend_min_price_timer' else {})}
