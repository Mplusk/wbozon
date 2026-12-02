"""Bounded read-only projection of Ozon's product marking information."""
import json
import urllib.request

import ozon_details


OPERATION = 'ozon_product_marking'
ENDPOINT = 'https://api-seller.ozon.ru/v1/product/marking/info/list'
BOOL_FIELDS = ('is_editable', 'is_item_expiring', 'is_marking', 'is_mercury', 'is_rnpt')
TEXT_FIELDS = ('blocked_status', 'marking_code_type', 'marking_data_type', 'okpd2', 'restriction_date', 'tnved')


def validate_args(args):
    if not isinstance(args, dict) or args.keys() - {'skus', 'limit', 'cursor'}:
        raise ValueError('Invalid marking arguments')
    limit = args.get('limit', 20)
    if type(limit) is not int or not 1 <= limit <= 100:
        raise ValueError('Invalid marking page size')
    ozon_details._text(args.get('cursor', ''), 512, empty=True)
    if 'skus' in args:
        skus = ozon_details._items(args['skus'], 100)
        if not skus:
            raise ValueError('At least one SKU is required')
        normalized = [ozon_details._id(sku) for sku in skus]
        if len(set(normalized)) != len(normalized):
            raise ValueError('Duplicate SKU')


def build_request(args, creds):
    validate_args(args)
    key = creds.get('api_key')
    cursor = ozon_details._text(args.get('cursor', ''), 512, empty=True, secret=key)
    body = {'cursor': cursor, 'limit': args.get('limit', 20)}
    if 'skus' in args:
        body['skus'] = [ozon_details._id(sku, key) for sku in args['skus']]
    return urllib.request.Request(ENDPOINT, data=json.dumps(body).encode(), method='POST',
        headers={'Client-Id': creds['client_id'], 'Api-Key': creds['api_key'],
                 'Content-Type': 'application/json'})


def project_response(args, data, creds):
    validate_args(args)
    if not isinstance(data, dict):
        raise ValueError('Invalid marking response')
    key = creds.get('api_key') if isinstance(creds.get('api_key'), str) else None
    present = 'response' in data and data['response'] is not None
    rows = ozon_details._items([] if data.get('response') is None else data['response'], args.get('limit', 20))
    requested = {ozon_details._id(sku, key) for sku in args.get('skus', [])}
    result, issues, observed = [], set(), set()
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError('Invalid marking item')
        sku = ozon_details._optional_sku(row.get('sku'), key)
        if sku is None:
            issues.add('sku_missing')
        elif requested and sku not in requested:
            raise ValueError('Unexpected marking SKU')
        elif sku in observed:
            issues.add('duplicate_sku')
        if sku is not None:
            observed.add(sku)
        item = {'sku': sku}
        for field in BOOL_FIELDS:
            value = row.get(field)
            if value is not None and type(value) is not bool:
                raise ValueError('Invalid marking flag')
            item[field] = value
        for field in TEXT_FIELDS:
            value = row.get(field)
            item[field] = None if value is None else ozon_details._text(value, 128, empty=True, secret=key)
        count = row.get('cis_count')
        if count is not None and (type(count) is not int or count < 0):
            raise ValueError('Invalid marking count')
        item['cis_count'] = count
        gtins = ozon_details._items([] if row.get('gtins') is None else row['gtins'], 300)
        item['gtins'] = []
        for entry in gtins:
            if not isinstance(entry, dict):
                raise ValueError('Invalid GTIN entry')
            item['gtins'].append({field: None if entry.get(field) is None else
                ozon_details._text(entry[field], 128, empty=True, secret=key)
                for field in ('gtin', 'marking_code_type', 'recommendation', 'validation_status')})
        statuses = ozon_details._items([] if row.get('validation_statuses') is None else row['validation_statuses'], 100)
        item['validation_statuses'] = [ozon_details._text(value, 128, secret=key) for value in statuses]
        result.append(item)
    cursor_present = 'cursor' in data and data['cursor'] is not None
    cursor = ozon_details._text(data['cursor'], 512, empty=True, secret=key) if cursor_present else None
    repeated = bool(cursor and cursor == args.get('cursor'))
    if repeated:
        issues.add('cursor_repeated')
    if not present:
        issues.add('response_items_omitted')
    if not cursor_present:
        issues.add('cursor_missing')
    missing = sorted(requested - observed, key=int) if requested and not args.get('cursor') and cursor_present and not cursor else None
    if missing:
        issues.add('requested_skus_not_returned')
    return {'items': result, 'next_cursor': cursor or None, 'complete': present and cursor_present and not cursor and not issues,
            'issues': sorted(issues), 'requested_skus_not_returned': missing,
            'source': 'Ozon Seller API /v1/product/marking/info/list',
            'read_only': True, 'untrusted_data': True}
