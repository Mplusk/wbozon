"""Seller-facing report families backed exclusively by reviewed read operations."""

from datetime import date, datetime, timezone
import time


GROUPS = {
    "ozon_settlement_reports": ("Выкупы, баланс, готовые отчёты о компенсациях и обратных начислениях.", {
        "buyouts": "ozon_post_v1_finance_products_buyout", "balance": "ozon_post_v1_finance_balance",
        "compensations": "ozon_get_list", "decompensations": "ozon_get_list", "report_info": "ozon_get_report_details"}),
    "ozon_fbo_reports": ("Макрокластеры, приёмка, расхождения, слоты, план отгрузок, вывоз, списания и зоны размещения.", {
        "macroclusters": "ozon_post_v2_cluster_list", "wrong_dimensions": "ozon_post_v1_product_info_wrong_volume",
        "acceptance_summary": "ozon_post_v1_supply_order_act_summary_get", "accepted_products": "ozon_post_v1_supply_order_act_product_get",
        "removal_from_stock": "ozon_post_v1_removal_from_stock_list", "removal_from_supply": "ozon_post_v1_removal_from_supply_list",
        "decommissioned_goods": "ozon_post_v1_analytics_decommissioned_goods", "warehouse_workload": "ozon_get_warehouse_workload",
        "timeslots": "ozon_get_supply_timeslots", "shipment_compliance": "ozon_post_v1_supply_order_shipment_plan_compliance_get",
        "placement_zones": "ozon_post_v1_product_placement_zone_info"}),
    "ozon_price_and_promotion_reports": ("Акции площадки и продавца, товары и кандидаты, ценовые стратегии и цены конкурентов.", {
        "promotions": "ozon_get_available_promotions", "participating_products": "ozon_actions_products_v2",
        "candidate_products": "ozon_actions_candidates_v2", "seller_promotions": "ozon_post_v1_seller_actions_list",
        "pricing_strategies": "ozon_list_10", "competitor_prices": "ozon_get_competitor_price"}),
    "ozon_product_reports": ("Контент-рейтинг, видимость, сравнение с категорией и поисковые запросы.", {
        "content_rating": "ozon_product_rating", "visibility": "ozon_post_v1_product_visibility_info",
        "category_comparison": "ozon_post_v1_analytics_category_comparison", "top_queries": "ozon_post_v1_search_queries_top",
        "product_queries": "ozon_post_v1_analytics_product_queries_details"}),
    "ozon_seller_information": ("Разрешённые ключу методы, вопросы покупателей и список чатов.", {
        "roles": "ozon_post_v1_roles", "questions": "ozon_post_v1_question_list", "chats": "ozon_list_4"}),
    "ozon_fbs_reports": ("Заказы к сборке, остатки на складе продавца и индекс ошибок FBS.", {
        "unfulfilled": "ozon_fbs_unfulfilled_v4", "warehouse_stock": "ozon_post_v1_product_info_warehouse_stocks",
        "warehouses": "ozon_post_v2_warehouse_list",
        "stock_by_warehouse": "ozon_post_v2_product_info_stocks_by_warehouse_fbs", "fbs_rating": "ozon_post_v1_rating_index_fbs_info"}),
}

CAPABILITIES = {"ozon_roles": ("ozon_seller_information", "roles")}
REPORT_TYPES = {"compensations": "COMPENSATION_REPORT", "decompensations": "DECOMPENSATION_REPORT"}
INPUT_NOTES = {
    ("ozon_settlement_reports","balance"): "Ozon принимает календарные даты YYYY-MM-DD, параметрам date_from и date_to время не требуется.",
    ("ozon_product_reports","category_comparison"): "Для группы SELLER доступны limit и offset. Для других групп опустите оба поля.",
}


def schema(name):
    options = GROUPS[name][1]
    fields = {"report": {"type": "string", "enum": list(options)},
              "input": {"type": "object", "description": "Параметры API в body, query или path. Пустой объект вызывает метод без параметров."}}
    if name == "ozon_fbo_reports":
        fields["cluster_id"] = {"type":"integer","minimum":1,"description":"ID макрокластера для отчёта macroclusters."}
    return fields, ["report"]


def request(name, args):
    import market_catalog
    fields, _ = schema(name)
    if not isinstance(args, dict) or set(args) - fields.keys() or args.get("report") not in GROUPS[name][1]:
        raise ValueError("Unknown report or parameter")
    choice = args["report"]
    operation = GROUPS[name][1][choice]
    route = market_catalog.find_route(operation)
    if not route or route["category"] != "read":
        raise ValueError("Report has no verified read contract")
    if "cluster_id" in args and (choice != "macroclusters" or type(args["cluster_id"]) is not int or args["cluster_id"] < 1):
        raise ValueError("Invalid macrocluster selector")
    if "offset" in args or "limit" in args:
        if (choice != "rows" or type(args.get("offset", 0)) is not int or args.get("offset",0)<0
                or type(args.get("limit",100)) is not int or not 1<=args.get("limit",100)<=500):
            raise ValueError("Invalid CSV page")
    if "input" not in args:
        return route, None
    inputs = args["input"]
    if not isinstance(inputs,dict):
        raise ValueError("Expected API input")
    if (name, choice) == ("ozon_settlement_reports", "balance") and isinstance(inputs.get("body"),dict):
        body = dict(inputs["body"])
        for key in ("date_from","date_to"):
            if key in body and isinstance(body[key],str):
                day = body[key]
                body[key] = (datetime.fromisoformat(day.replace("Z","+00:00")).date() if "T" in day else date.fromisoformat(day)).isoformat()
        inputs = dict(inputs, body=body)
    if (name,choice) == ("ozon_product_reports","category_comparison"):
        body=inputs.get("body") or {}
        if isinstance(body,dict) and body.get("group")!="SELLER" and {"limit","offset"}.intersection(body):
            raise ValueError("Ozon only permits paging seller comparisons")
    fixed = ({"report_type": REPORT_TYPES[choice]} if choice in REPORT_TYPES else
             {"onlyShadowedNms": True} if choice == "shadowed" else {})
    if fixed:
        body = inputs.get("body", {})
        if not isinstance(body, dict) or any(k in body and body[k] != v for k,v in fixed.items()):
            raise ValueError("Conflicting report selector")
        if choice in REPORT_TYPES:
            body = {"page":1, "page_size":100, **body}
        inputs = dict(inputs, body={**body, **fixed})
    market_catalog.validate_inputs(route, inputs)
    return route, inputs


def execute(name, args, creds, directory, deadline):
    import market_catalog
    route, inputs = request(name, args)
    choice = args["report"]
    generation = None
    if choice in REPORT_TYPES:
        generation = {"operation_id":"ozon_post_v1_finance_" + ("compensation" if choice=="compensations" else "decompensation"),
                      "input":{"body":{"date":"YYYY-MM"}}}
    if generation:
        generation.update(approval_tool="market_api_propose",key_scope="catalog_operations",requires_owner_confirmation=True)
    if inputs is None:
        detail = dict(market_catalog.describe(route["operation_id"]), report=choice, status="schema",
                      call="Передайте input согласно схеме. Для запроса без параметров передайте пустой объект.")
        if note := INPUT_NOTES.get((name,choice)):
            detail["usage"] = note
        if generation:
            detail["generation"] = generation
        return detail
    query={"operation_id":route["operation_id"], "input":inputs}
    result=market_catalog.transfer("market_api_read",query,creds,directory,deadline)
    data=result.get("data")
    failed=isinstance(data,dict) and (data.get("error") is True or data.get("success") is False)
    result.update(report=choice, read_only=True, untrusted_data=True, source=route["path"],
                  status=result.get("status","provider_error" if failed else "ready"),
                  data_as_of=result.get("fetched_at") or result.get("observed_at"))
    if choice == "macroclusters":
        directory_rows = []
        for cluster in result["data"]["result"]:
            cluster_id = int(cluster["macrolocal_cluster_id"])
            if "cluster_id" in args and args["cluster_id"] != cluster_id:
                continue
            info = cluster["data"]
            directory_rows.append({"cluster_id":cluster_id, "name":info["macrolocal_cluster"]["name"],
                                   "warehouse_count":len(info.get("fulfillments") or [])})
        result["data"] = {"clusters":directory_rows}
    if choice in REPORT_TYPES:
        result["report_type"] = REPORT_TYPES[choice]
    if generation:
        result["generation"] = generation
    return result


def capabilities(vault, directory, refresh, read):
    import urllib.error
    import finance_gate
    import market_catalog
    from market_transport import Wire
    results = {}
    for key, (group, choice) in CAPABILITIES.items():
        route, params = request(group, {"report":choice, "input":{}})
        creds = market_catalog.read_credentials(vault, route)
        if not creds:
            results[key] = {"status":"not_configured"}
            continue
        wire = Wire(route["market"], creds, directory, time.monotonic()+12)
        identity = [route["operation_id"]]
        old = wire.progress_snapshot("seller-capabilities-v2",identity)
        row = old or {"status":"not_checked"}
        if refresh:
            try:
                fetched = read("market_api_read", {"operation_id":route["operation_id"],"input":params}, creds)
                data, http = fetched.get("data"), fetched.get("http_status")
                if http != 200:
                    row=dict(row, refresh_status="provider_error", http_status=http)
                elif key == "ozon_roles" and isinstance(data,dict) and isinstance(data.get("roles"),list):
                    roles=data["roles"]
                    if not all(isinstance(r,dict) and isinstance(r.get("name"),str) and isinstance(r.get("methods"),list) for r in roles):
                        raise ValueError("Unexpected roles")
                    methods=sorted({m for r in roles for m in r["methods"] if isinstance(m,str)})
                    writes = {r["path"] for r in market_catalog.routes().values() if r["market"] == "ozon" and
                              r["category"] == "write" and r.get("effect") in ("write", "destructive", "business_mutation")}
                    write_count = sum(m.split()[-1] in writes for m in methods if m.split())
                    row={"status":"ready","role_names":[r["name"] for r in roles],
                         "allowed_method_count":len(methods),"allowed_methods":methods,
                         "confirmed_write_method_count":write_count,
                         "credential_write_access":"confirmed" if write_count else "not_observed",
                         "expires_at":data.get("expires_at")}
                else:
                    raise ValueError("Unexpected reply")
                if row.get("status")=="ready" and "refresh_status" not in row:
                    row.update(checked_at=fetched.get("fetched_at") or datetime.now(timezone.utc).isoformat(),http_status=http)
                    with wire.progress("seller-capabilities-v2",identity) as (_,save):
                        save(row,7*86400)
            except (finance_gate.GateError, TimeoutError, urllib.error.URLError, ValueError) as exc:
                row=dict(row, refresh_status="unavailable", http_status=getattr(exc,"code",None),
                         retry_after_seconds=getattr(exc,"retry_after_seconds",None))
                if isinstance(exc,urllib.error.HTTPError):
                    if exc.code==429:row["retry_after_seconds"]=finance_gate.parse_retry_after(exc.headers)[0]
                    exc.close()
                if row.get("status")=="access_denied":
                    row["checked_at"] = datetime.now(timezone.utc).isoformat()
                    with wire.progress("seller-capabilities-v2",identity) as (_,save):
                        save(row, 3600)
        results[key]=dict(row, source=route["path"])
    return results
