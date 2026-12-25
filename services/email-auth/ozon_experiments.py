"""Local, encrypted plans and conservative measurements of Ozon card changes."""
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

import market_history
import ozon_development as dev


METRICS = frozenset(("units_per_1000_impressions","units_per_1000_card_views","cart_events_per_card_view"))


def _period(values, prefix):
    first=date.fromisoformat(values[prefix+"_from"])
    last=date.fromisoformat(values[prefix+"_to"])
    length=(last-first).days+1
    if not 7<=length<=31 or length%7:
        raise ValueError("Каждый период должен состоять из целого числа недель, от 7 до 28 дней.")
    return first,last,length


def create(read, store, key, args, creds):
    if not store.subject:
        raise ValueError("План доступен только создавшему приложению.")
    if args.get("primary_metric") not in METRICS:
        raise ValueError("Неизвестный показатель эксперимента.")
    a,b,count = _period(args,"a")
    c,d,second = _period(args,"b")
    if count!=second or a.weekday()!=c.weekday() or c<=b or (d-a).days>100:
        raise ValueError("Периоды должны быть непересекающимися, одинаковой длины и начинаться в один день недели.")
    sku=str(args["sku"])
    snapshot=read("ozon_card_snapshot",{"sku":sku})
    rows=snapshot.get("items")
    if not isinstance(rows,list) or len(rows)!=1 or not rows[0].get("media_reorder_ready"):
        raise ValueError("Исходная обложка товара не подтверждена.")
    product=rows[0]
    proposed=args["variant_b_image"]
    if dev.safe_url(proposed)!=proposed or proposed==product["media"]["primary_image"]:
        raise ValueError("Нужна другая публичная HTTPS-ссылка без подписи.")
    plan = {"product":{"sku":sku,"offer_id":product["offer_id"],"product_id":product["product_id"]},
            "variants":{"A":{"image":product["media"]["primary_image"],"baseline_revision":product["revision"],
                             "from":a.isoformat(),"to":b.isoformat()},
                        "B":{"image":proposed,"from":c.isoformat(),"to":d.isoformat()}},
            "primary_metric":args["primary_metric"],"minimum_card_views":args.get("minimum_card_views",1000),
            "minimum_ordered_units":args.get("minimum_ordered_units",30),
            "comparison_type":"sequential_quasi_experiment", "marketplace_change":False,
            "limitations":["Случайное распределение покупателей не подтверждено.",
                           "Публикация варианта B требует отдельной заявки и подтверждения владельца."]}
    owner=market_history.scope("ozon",creds)
    archive=market_history.History(store.portal.finance_gate_dir)
    # The product read above authenticated this credential.
    archive.confirm(creds,owner)
    experiment_id=dev.digest([key,store.subject,args["request_id"]])[:32]
    dataset="development_experiment_"+dev.digest([key,store.subject])[:32]+"_"+experiment_id
    with archive.db() as db:
        found=db.execute("SELECT day FROM days WHERE scope=? AND dataset=? ORDER BY day LIMIT 1",
                         (owner,dataset)).fetchone()
    if found:
        saved=archive.read_days(owner,dataset,found[0],found[0])[found[0]][1][0]
        if saved["plan"]!=plan:
            raise ValueError("Этот request_id уже использован для другого плана.")
        return saved
    now=market_history.utc()
    result={"experiment_id":experiment_id,"status":"planned","created_at":now,"plan":plan,
            "read_only_marketplace":True}
    archive.save_day(owner,dataset,now[:10],[result],now)
    return result


def _load(store, key, experiment_id, creds):
    if not store.subject or not re.fullmatch(r"[0-9a-f]{32}",experiment_id):
        raise ValueError("Неизвестный эксперимент.")
    owner=market_history.scope("ozon",creds)
    archive=market_history.History(store.portal.finance_gate_dir)
    dataset="development_experiment_"+dev.digest([key,store.subject])[:32]+"_"+experiment_id
    with archive.db() as db:
        found=db.execute("SELECT day FROM days WHERE scope=? AND dataset=? ORDER BY day LIMIT 1",
                         (owner,dataset)).fetchone()
    if not found or not archive.authorized(creds,owner):
        raise ValueError("Эксперимент недоступен этому приложению или аккаунту.")
    result=archive.read_days(owner,dataset,found[0],found[0])[found[0]][1]
    if len(result)!=1 or result[0].get("experiment_id")!=experiment_id:
        raise ValueError("История эксперимента повреждена.")
    return result[0],archive,owner


def _snapshots(archive, owner, kind, product_id, first, last):
    prefix="development_"+kind+"_"+dev.digest(product_id)[:32]+"_"
    with archive.db() as db:
        rows=db.execute("SELECT dataset,day FROM days WHERE scope=? AND dataset GLOB ? AND day BETWEEN ? AND ? LIMIT 601",
                        (owner,prefix+"*",first.isoformat(),last.isoformat())).fetchall()
    if len(rows)>600:
        raise ValueError("Слишком много снимков для проверки.")
    result={}
    for dataset,day in rows:
        row=archive.read_days(owner,dataset,day,day)[day][1]
        if len(row)!=1:
            raise ValueError("История наблюдений повреждена.")
        result.setdefault(day,[]).append(row[0])
    return result


def _sum(rows, name):
    if not rows or any(row.get(name) is None for row in rows):
        return None
    try:
        numbers=[Decimal(str(row[name])) for row in rows]
    except (InvalidOperation,ValueError):
        return None
    return sum(numbers) if all(v.is_finite() and v>=0 for v in numbers) else None


def _ratio(num,den,multiplier=1):
    if num is None or den is None or den<=0:
        return None
    return str((num*multiplier/den).quantize(Decimal("0.0001"),rounding=ROUND_HALF_UP))


def measure(read, store, key, experiment_id, creds):
    saved,archive,owner=_load(store,key,experiment_id,creds)
    plan=saved["plan"]
    a,b=plan["variants"]["A"],plan["variants"]["B"]
    today=datetime.now(timezone.utc).date()
    first,last=date.fromisoformat(a["from"]),date.fromisoformat(b["to"])
    if last>=today:
        return {"experiment_id":experiment_id,"status":"inconclusive",
                "reason":"period_not_completed","plan":plan,"read_only_marketplace":True}
    issues=[]
    try:
        report=read("ozon_sku_daily",{"sku":plan["product"]["sku"],"date_from":first.isoformat(),
                                     "date_to":last.isoformat(),"limit":100,"include_funnel":True,"mode":"details"})
    except Exception:
        report={"items":[],"complete":False,"source_issues":[{"status":"analytics_unavailable"}]}
    rows=report.get("items") if isinstance(report.get("items"),list) else []
    by_day={}
    for item in rows:
        day=item.get("date") if isinstance(item,dict) else None
        if not isinstance(day,str) or day in by_day or str(item.get("sku"))!=plan["product"]["sku"]:
            issues.append("analytics_duplicate_or_identity_mismatch")
            continue
        by_day[day]=item
    if not report.get("complete") or report.get("next_cursor") is not None:
        issues.append("analytics_period_incomplete")
    cards=_snapshots(archive,owner,"card",plan["product"]["product_id"],first,last)
    prices=_snapshots(archive,owner,"price",plan["product"]["product_id"],first,last)
    summaries=[]
    all_prices=set()
    for name,variant in (("A",a),("B",b)):
        start,end=date.fromisoformat(variant["from"]),date.fromisoformat(variant["to"])
        days=[(start+timedelta(days=i)).isoformat() for i in range((end-start).days+1)]
        usable=[]
        excluded=[]
        for day in days:
            observed={r.get("media",{}).get("primary_image") for r in cards.get(day,[]) if r.get("media_reorder_ready")}
            if len(observed)>1:
                excluded.append(day)
                continue
            if observed!={variant["image"]}:
                issues.append("cover_history_incomplete_or_changed")
                continue
            if day not in by_day:
                issues.append("analytics_days_missing")
                continue
            usable.append(by_day[day])
            day_prices={r.get("seller_prices",{}).get("price") for r in prices.get(day,[])
                        if r.get("currency")=="RUB" and r.get("seller_prices",{}).get("price") is not None}
            if len(day_prices)!=1:
                issues.append("price_history_incomplete_or_changed")
            all_prices.update(day_prices)
        orders=_sum(usable,"ordered_units")
        views=_sum(usable,"hits_view_pdp")
        carts=_sum(usable,"hits_tocart_pdp")
        if (len(usable)!=len(days)-len(excluded) or "analytics_duplicate_or_identity_mismatch" in issues or
                not report.get("complete") and report.get("base_metrics_complete") is not True):
            orders=views=carts=None
        summaries.append({"variant":name,"expected_days":len(days),"observed_days":len(usable),
            "excluded_transition_days":excluded,"ordered_units":str(orders) if orders is not None else None,
            "card_views":str(views) if views is not None else None,"add_to_cart":str(carts) if carts is not None else None,
            "units_per_1000_card_views":_ratio(orders,views,1000),"cart_events_per_card_view":_ratio(carts,views),
            "units_per_1000_impressions":None,"search_impressions":None})
    if len(all_prices)>1:
        issues.append("seller_price_changed")
    if any(item["card_views"] is None or Decimal(item["card_views"])<plan["minimum_card_views"] or
           item["ordered_units"] is None or Decimal(item["ordered_units"])<plan["minimum_ordered_units"] for item in summaries):
        issues.append("sample_too_small_or_unknown")
    # Existing daily sources do not establish historical delivery, stock and ad conditions.
    issues.extend(("stock_history_not_verified","delivery_history_not_verified","advertising_conditions_not_verified"))
    if plan["primary_metric"]=="units_per_1000_impressions":
        issues.append("comparable_impressions_unavailable")
    return {"experiment_id":experiment_id,"status":"inconclusive","comparison_type":"sequential_quasi_experiment",
            "primary_metric":plan["primary_metric"],"variants":summaries,
            "source":"/v1/analytics/data","data_as_of":report.get("data_as_of"),
            "coverage":"partial" if issues else "complete","limitations":sorted(set(issues)),
            "winner":None,"causal_effect_confirmed":False,"read_only_marketplace":True}
