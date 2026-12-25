"""Read-only preparation of an Ozon FBO shipment; no Ozon draft is created."""
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
import re

import ozon_development as dev
import ozon_details
import market_history


def _id(value, *, provider=False):
    # Caller-supplied large IDs must be strings to survive JSON/JS exactly.
    if type(value) is int and 0 < value <= (9223372036854775807 if provider else 9007199254740991):
        return str(value)
    if isinstance(value, str) and value.isascii() and value.isdecimal() and not value.startswith("0"):
        number = int(value)
        if 0 < number <= 9223372036854775807:
            return value
    raise ValueError("SKU or cluster identifier is invalid or not exactly represented")


def _dimensions(row):
    unit = row.get("dimension_unit")
    weight_unit = row.get("weight_unit")
    factors = {"mm": Decimal("1"), "cm": Decimal("10"), "in": Decimal("25.4")}
    weights = {"g": Decimal("1"), "kg": Decimal("1000")}
    try:
        if any(type(row[k]) is not int for k in ("height", "width", "depth")):
            return None
        dims = [Decimal(str(row[k])) for k in ("height", "width", "depth")]
    except (KeyError, TypeError, ValueError, InvalidOperation):
        return None
    if unit not in factors or any(not x.is_finite() or x <= 0 or x > 100000 for x in dims):
        return None
    mm = [x*factors[unit] for x in dims]
    volume = mm[0]*mm[1]*mm[2]/Decimal("1000000")
    value=row.get("weight")
    grams=(Decimal(value)*weights[weight_unit] if weight_unit in weights and type(value) is int and 0<value<=100000000 else None)
    return {"height":str(dims[0]),"width":str(dims[1]),"depth":str(dims[2]),
            "dimension_unit":unit,"weight":str(value) if grams is not None else None,
            "weight_unit":weight_unit if grams is not None else None,
            "volume_litres":format(volume,"f"),
            "weight_grams":format(grams.quantize(Decimal("0.01"),rounding=ROUND_HALF_UP),"f") if grams is not None else None}


def cargoes(args, creds, directory, deadline):
    """Read one FBO supply's cargo structure without creating labels or cargoes."""
    supply_id = _id(args["supply_id"])
    offset, limit = args.get("offset", 0), args.get("limit", 50)
    source = "/v1/cargoes/supplies/get"
    result = {"tool":"ozon_supply_cargoes", "supply_id":supply_id, "items":[],
              "complete":False, "next_offset":None, "source":source,
              "observed_at":market_history.utc(), "data_as_of":None,
              "account_id":market_history.scope("ozon",creds), "timezone":"UTC",
              "read_only":True, "untrusted_data":True, "source_issues":[],
              "cargo_content":"not_read", "labels_created":False}
    secret = creds.get("api_key")

    def opaque(value):
        if value in (None, ""):
            return None
        value = ozon_details._text(value, 512, secret=secret)
        if re.search(r"\s", value) or "://" in value:
            raise ValueError("Invalid cargo identifier")
        return value

    try:
        operation = "ozon_post_v1_cargoes_supplies_get"
        route = dev.market_catalog.find_route(operation)
        if not route or route.get("category") != "read" or route.get("effect") != "pure_read":
            raise ValueError("Cargo route is not a verified read")
        data, stamp = dev.fetch(operation, {"supply_ids":[supply_id]}, creds, directory, deadline)
        result["data_as_of"] = stamp
        found = ozon_details._items(data.get("supplies_cargoes"), 1)
        missing = ozon_details._items(data.get("not_found_supply_ids"), 1)
        missing = [_id(x, provider=True) for x in missing]
        if any(x != supply_id for x in missing) or (found and missing):
            raise ValueError("Supply identity conflict")
        if missing:
            result.update(status="supply_not_found", source_issues=[{"source":source,"status":"supply_not_found"}])
            return result
        if len(found) != 1 or not isinstance(found[0], dict) or _id(found[0].get("supply_id"), provider=True) != supply_id:
            raise ValueError("Supply identity unavailable")
        supply = found[0]
        unassigned = ozon_details._items(supply.get("cargoes_without_transport_cargoes"), 10000)
        transports = ozon_details._items(supply.get("transport_cargoes"), 10000)
        result["supply_bundle_id"] = opaque(supply.get("bundle_id"))
        rows, seen_cargoes, seen_transports = [], set(), set()

        def add_cargo(row, transport_id=None):
            if not isinstance(row,dict):
                raise ValueError("Invalid cargo")
            ident = _id(row.get("cargo_id"), provider=True)
            if ident in seen_cargoes:
                raise ValueError("Duplicate cargo identifier")
            seen_cargoes.add(ident)
            rows.append({"kind":"cargo", "cargo_id":ident, "transport_cargo_id":transport_id,
                         "barcode":opaque(row.get("barcode")), "bundle_id":opaque(row.get("bundle_id"))})

        for row in unassigned:
            add_cargo(row)
        for row in transports:
            if not isinstance(row,dict):
                raise ValueError("Invalid transport cargo")
            ident = _id(row.get("transport_cargo_id"), provider=True)
            if ident in seen_transports:
                raise ValueError("Duplicate transport cargo identifier")
            seen_transports.add(ident)
            kind = opaque(row.get("type"))
            if kind and not re.fullmatch(r"[A-Z_]{1,80}",kind):
                raise ValueError("Invalid transport cargo type")
            rows.append({"kind":"transport", "transport_cargo_id":ident, "type":kind,
                         "bundle_id":opaque(row.get("bundle_id"))})
            for cargo in ozon_details._items(row.get("cargoes"), 10000):
                add_cargo(cargo, ident)
            if len(rows) > 10000:
                raise ValueError("Too many cargoes")
        page = rows[offset:offset+limit]
        next_offset = offset+limit if offset+limit < len(rows) else None
        result.update(status="available" if not offset and next_offset is None else "partial",
                      complete=not offset and next_offset is None,
                      coverage="current_provider_response", next_offset=next_offset,
                      pagination_snapshot=False, cargo_count=len(seen_cargoes),
                      transport_cargo_count=len(seen_transports),
                      unassigned_cargo_count=len(unassigned),
                      items=[] if args.get("mode")=="summary" else page)
        if args.get("mode")=="summary":
            result.update(status="available", complete=True, next_offset=None)
        return result
    except dev.ERRORS as exc:
        problem = dev.issue(source,exc)
        result.update(status=problem["status"],source_issues=[problem])
        for key in ("http_status","retry_after_seconds"):
            if key in problem:
                result[key] = problem[key]
        return result


def read(args, creds, directory, deadline):
    """Verify one user-selected set. Missing evidence is never treated as zero."""
    items=args["supply_items"]
    if not isinstance(items,list) or not 1 <= len(items) <= 50:
        raise ValueError("Choose one to fifty SKUs")
    selections=[]
    for item in items:
        if not isinstance(item,dict) or set(item)!={"sku","quantity"}:
            raise ValueError("Each item requires one SKU and quantity")
        sku=_id(item["sku"])
        quantity=item["quantity"]
        if type(quantity) is not int or not 1<=quantity<=100000:
            raise ValueError("Invalid supplied quantity")
        selections.append((sku,quantity))
    if len({x[0] for x in selections})!=len(selections):
        raise ValueError("The same SKU cannot occur twice")
    cluster_id=_id(args["macrolocal_cluster_id"])
    scheme=args["supply_scheme"]
    if scheme not in ("DIRECT","CROSSDOCK"):
        raise ValueError("Unsupported FBO supply scheme")
    skus=[x[0] for x in selections]
    timestamps=[]
    raw,stamp=dev.fetch("ozon_product_info_list",{"sku":skus},creds,directory,deadline)
    timestamps.append(stamp)
    mapping=ozon_details._products({"skus":skus},raw,creds.get("api_key"))
    if mapping["conflicts"] or mapping["unmatched_row_indices"]:
        raise ValueError("Conflicting product identities")
    products=mapping["items"]
    ids=[x["product_id"] for x in products if x.get("product_id")]
    attrs=stocks={}
    if ids:
        raw,stamp=dev.fetch("ozon_product_attributes",{"filter":{"product_id":ids,"visibility":"ALL"},
                                                       "limit":100},creds,directory,deadline)
        timestamps.append(stamp)
        records=raw.get("result")
        if not isinstance(records,list) or raw.get("total") not in (None,len(records)) or raw.get("last_id") not in (None,""):
            raise ValueError("Incomplete product attributes")
        attrs={str(r.get("id")):r for r in records if isinstance(r,dict)}
        if len(attrs)!=len(records):
            raise ValueError("Duplicate product attributes")
        raw,stamp=dev.fetch("ozon_stocks_info",{"filter":{"product_id":ids,"visibility":"ALL"},
                                                "limit":100},creds,directory,deadline)
        timestamps.append(stamp)
        records=raw.get("items")
        total=raw.get("total_items",raw.get("total"))
        if (not isinstance(records,list) or type(total) is not int or total!=len(records) or
                raw.get("total") not in (None,total)):
            raise ValueError("Incomplete stock information")
        stocks={str(r.get("product_id")):r for r in records if isinstance(r,dict)}
        if len(stocks)!=len(records):
            raise ValueError("Duplicate product stock records")
    raw,stamp=dev.fetch("ozon_list_5",{"cluster_type":"CLUSTER_TYPE_OZON"},creds,directory,deadline)
    timestamps.append(stamp)
    clusters=raw.get("clusters")
    if not isinstance(clusters,list):
        raise ValueError("Cluster directory unavailable")
    found=[c for c in clusters if isinstance(c,dict) and str(c.get("macrolocal_cluster_id"))==cluster_id]
    if not found:
        raise ValueError("The requested Ozon macrolocal cluster was not found")
    cluster_names={c.get("name") for c in found if isinstance(c.get("name"),str)}
    warehouses=[]
    for cluster in found:
        groups=cluster.get("logistic_clusters")
        if not isinstance(groups,list):
            raise ValueError("Incomplete cluster directory")
        for group in groups:
            if not isinstance(group,dict) or not isinstance(group.get("warehouses"),list):
                raise ValueError("Incomplete cluster warehouses")
            for warehouse in group["warehouses"]:
                if not isinstance(warehouse,dict) or warehouse.get("warehouse_id") is None:
                    raise ValueError("Incomplete warehouse identity")
                warehouses.append({"warehouse_id":_id(warehouse["warehouse_id"],provider=True),
                                   "name":warehouse.get("name"),"type":warehouse.get("type")})
    unique={}
    for warehouse in warehouses:
        ident=warehouse["warehouse_id"]
        if ident in unique and unique[ident]!=warehouse:
            raise ValueError("Ambiguous warehouse identity")
        unique[ident]=warehouse
    warehouse_rows=sorted(unique.values(),key=lambda item:int(item["warehouse_id"]))
    offset,limit=args.get("offset",0),args.get("limit",50)
    warehouse_page=warehouse_rows[offset:offset+limit]
    next_offset=offset+limit if offset+limit<len(warehouse_rows) else None
    output=[]
    for sku,quantity in selections:
        matched=[p for p in products if sku in p.get("sku_candidates",[])]
        result={"sku":sku,"quantity":quantity,"quantity_source":"user_provided",
                "product_id":None,"offer_id":None,"name":None,"fbo_sku_confirmed":False,
                "fbo_stock":None,"packaging":None,"total_volume_litres":None,"status":"identity_unavailable"}
        if len(matched)==1 and not matched[0].get("incomplete_fields"):
            product=matched[0]
            pid=product["product_id"]
            result.update(product_id=pid,offer_id=product["offer_id"],name=product["name"])
            attr=attrs.get(pid)
            stock=stocks.get(pid)
            if (isinstance(attr,dict) and attr.get("offer_id")==product["offer_id"] and
                    isinstance(stock,dict) and stock.get("offer_id")==product["offer_id"] and
                    isinstance(stock.get("stocks"),list)):
                fbo=[s for s in stock["stocks"] if isinstance(s,dict) and s.get("type")=="fbo" and str(s.get("sku"))==sku]
                if len(fbo)==1:
                    entry=fbo[0]
                    present,reserved=entry.get("present"),entry.get("reserved")
                    if type(present) is int and present>=0 and type(reserved) is int and reserved>=0:
                        result["fbo_stock"]={"present":present,"reserved":reserved,"source":"/v4/product/info/stocks"}
                    result["fbo_sku_confirmed"]=True
                    result["packaging"]=_dimensions(attr)
                    if result["packaging"]:
                        unit=Decimal(result["packaging"]["volume_litres"])
                        result["total_volume_litres"]=format((unit*quantity).quantize(Decimal("0.0001")),"f")
                        result["status"]=("ready_for_provider_draft_check" if result["packaging"]["weight_grams"] is not None
                                          else "packaging_weight_unavailable")
                    else:
                        result["status"]="packaging_unavailable"
                else:
                    result["status"]="fbo_sku_unconfirmed"
            else:
                result["status"]="source_identity_unconfirmed"
        output.append(result)
    total=(sum(Decimal(x["total_volume_litres"]) for x in output)
           if all(x["total_volume_litres"] is not None for x in output) else None)
    return dev.public({"tool":"ozon_supply_draft_preview","items":output,
            "route":{"scheme":scheme,"macrolocal_cluster_id":cluster_id,
                     "cluster_names":sorted(cluster_names),"warehouses":warehouse_page,
                     "warehouse_count":len(warehouse_rows),"warehouse_offset":offset,
                     "next_warehouse_offset":next_offset,
                     "dropoff_warehouse_id":None,"dropoff_status":"requires_separate_provider_check" if scheme=="CROSSDOCK" else "not_applicable"},
            "total_volume_litres":format(total.quantize(Decimal("0.0001")),"f") if total is not None else None,
            "estimated_tariff":None,"currency":None,"tariff_status":"not_confirmed",
            "technical_draft_created":False,"draft_id":None,"can_book":False,
            "complete":False,"coverage":"preview_only","read_only":True,"untrusted_data":True,
            "next_cursor":None,"provisional_dates":[],
            "source":"Ozon Seller API /v3/product/info/list, /v4/product/info/attributes, /v4/product/info/stocks, /v1/cluster/list",
            "observed_at":market_history.utc(),"data_as_of":min(timestamps) if timestamps else None,
            "account_id":market_history.scope("ozon",creds),"timezone":"UTC",
            "source_issues":[{"source":"provider_draft","status":"not_created"},
                             {"source":"tariff","status":"not_confirmed"}],
            "note":"Объём рассчитан по размерам упаковки. Это локальный предпросмотр, а не заявка или бронь Ozon."})

def slots(args, creds, directory, deadline):
    """Read slots for a confirmed existing draft. Never create or book a draft."""
    from datetime import date, datetime, timedelta, timezone
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

    draft=int(_id(args["draft_id"]))
    scheme=args["supply_scheme"]
    selected=args["selected_warehouses"]
    if scheme not in ("DIRECT","CROSSDOCK","MULTI_CLUSTER") or not isinstance(selected,list) or not 1<=len(selected)<=20:
        raise ValueError("Invalid supply scheme or selected warehouses")
    if scheme!="MULTI_CLUSTER" and len(selected)!=1:
        raise ValueError("Direct and crossdock drafts select one cluster")
    selections=[]
    for row in selected:
        if not isinstance(row,dict) or set(row)!={"macrolocal_cluster_id","storage_warehouse_id"}:
            raise ValueError("Invalid cluster warehouse selection")
        selections.append({"macrolocal_cluster_id":int(_id(row["macrolocal_cluster_id"])),
                           "storage_warehouse_id":int(_id(row["storage_warehouse_id"]))})
    if len({x["macrolocal_cluster_id"] for x in selections})!=len(selections):
        raise ValueError("A cluster may be selected only once")
    start=date.fromisoformat(args["date_from"])
    end=date.fromisoformat(args["date_to"])
    today=datetime.now(timezone.utc).date()
    if start<today or end<start or end>today+timedelta(days=27):
        raise ValueError("The requested slot period must fit within 28 days from today UTC")
    info,stamp=dev.fetch("ozon_post_v2_draft_create_info",{"draft_id":draft},creds,directory,deadline)
    status=info.get("status")
    if status!="SUCCESS":
        return {"tool":"ozon_supply_slots_search","draft_id":str(draft),"status":
                "pending" if status=="IN_PROGRESS" else "draft_unavailable",
                "provider_status":status,"items":[],"complete":False,"next_cursor":None,
                "source":"/v2/draft/create/info","data_as_of":stamp,"observed_at":market_history.utc(),
                "account_id":market_history.scope("ozon",creds),"read_only":True,"technical_draft_created":False}
    if info.get("errors") not in (None,[]):
        return {"tool":"ozon_supply_slots_search","draft_id":str(draft),"status":"draft_has_errors",
                "items":[],"complete":False,"next_cursor":None,"source":"/v2/draft/create/info",
                "data_as_of":stamp,"observed_at":market_history.utc(),"account_id":market_history.scope("ozon",creds),
                "read_only":True,"technical_draft_created":False}
    clusters=info.get("clusters")
    if not isinstance(clusters,list) or not clusters:
        raise ValueError("Draft cluster data unavailable")
    available={}
    for cluster in clusters:
        if not isinstance(cluster,dict) or cluster.get("supply_type")!=scheme or not isinstance(cluster.get("warehouses"),list):
            raise ValueError("Draft supply scheme is not confirmed")
        cluster_id=int(_id(cluster.get("macrolocal_cluster_id"),provider=True))
        if cluster_id in available:
            raise ValueError("Duplicate draft cluster")
        choices=set()
        for warehouse in cluster["warehouses"]:
            storage=warehouse.get("storage_warehouse") if isinstance(warehouse,dict) else None
            if not isinstance(storage,dict):
                raise ValueError("Draft warehouse information is incomplete")
            ident=int(_id(storage.get("warehouse_id"),provider=True))
            if ident in choices:
                raise ValueError("Duplicate draft warehouse")
            choices.add(ident)
        available[cluster_id]=choices
    if (set(available)!={x["macrolocal_cluster_id"] for x in selections} or
            any(x["storage_warehouse_id"] not in available[x["macrolocal_cluster_id"]] for x in selections)):
        raise ValueError("Selected warehouse does not match this draft")
    body={"draft_id":draft,"supply_type":scheme,"date_from":start.isoformat(),"date_to":end.isoformat(),
          "selected_cluster_warehouses":selections}
    raw,stamp2=dev.fetch("ozon_post_v2_draft_timeslot_info",body,creds,directory,deadline)
    reason=raw.get("error_reason")
    if reason not in (None,"","UNSPECIFIED"):
        return {"tool":"ozon_supply_slots_search","draft_id":str(draft),"status":"provider_rejected",
                "reason":reason if isinstance(reason,str) and len(reason)<=100 and reason.replace("_","").isalnum() else "unknown",
                "items":[],"complete":False,"next_cursor":None,"source":"/v2/draft/timeslot/info",
                "data_as_of":stamp2,"observed_at":market_history.utc(),"account_id":market_history.scope("ozon",creds),
                "read_only":True,"technical_draft_created":False}
    result=raw.get("result")
    table=result.get("drop_off_warehouse_timeslots") if isinstance(result,dict) else None
    if (not isinstance(table,dict) or not isinstance(table.get("days"),list) or
            str(result.get("requested_date_from",""))[:10]!=start.isoformat() or
            str(result.get("requested_date_to",""))[:10]!=end.isoformat()):
        raise ValueError("Provider slot range is unconfirmed")
    tz=table.get("warehouse_timezone")
    try:
        ZoneInfo(tz)
    except (TypeError,ValueError,ZoneInfoNotFoundError):
        raise ValueError("Provider warehouse timezone is unconfirmed") from None
    slots=[]
    days=set()
    for day in table["days"]:
        if not isinstance(day,dict) or not isinstance(day.get("date_in_timezone"),str) or not isinstance(day.get("timeslots"),list):
            raise ValueError("Invalid provider day")
        day_date=date.fromisoformat(day["date_in_timezone"][:10])
        if day_date<start or day_date>end or day_date in days:
            raise ValueError("Duplicate or out-of-range provider day")
        days.add(day_date)
        for interval in day["timeslots"]:
            if not isinstance(interval,dict):
                raise ValueError("Invalid provider slot")
            begin,end_time=interval.get("from_in_timezone"),interval.get("to_in_timezone")
            if not isinstance(begin,str) or not isinstance(end_time,str) or "T" not in begin or "T" not in end_time:
                raise ValueError("Slot boundaries unavailable")
            left=datetime.fromisoformat(begin.replace("Z","+00:00"))
            right=datetime.fromisoformat(end_time.replace("Z","+00:00"))
            if (left.utcoffset() is None)!=(right.utcoffset() is None) or left>=right or left.date()!=day_date:
                raise ValueError("Invalid slot boundaries")
            slots.append({"date_in_timezone":day_date.isoformat(),"from_in_timezone":begin,"to_in_timezone":end_time})
            if len(slots)>5000:
                raise ValueError("Provider returned too many slots")
    if len({(x["from_in_timezone"],x["to_in_timezone"]) for x in slots})!=len(slots):
        raise ValueError("Duplicate provider slot")
    return {"tool":"ozon_supply_slots_search","draft_id":str(draft),
            "status":"available" if slots else "no_slots","items":slots,"complete":True,"next_cursor":None,
            "period":{"date_from":start.isoformat(),"date_to":end.isoformat()},
            "supply_scheme":scheme,"selected_cluster_warehouses":selections,
            "warehouse_timezone":tz,"timezone":tz,"source_issues":[],"provisional_dates":[],"coverage":"complete",
            "source":"/v2/draft/timeslot/info","data_as_of":min(stamp,stamp2),
            "observed_at":market_history.utc(),"account_id":market_history.scope("ozon",creds),
            "read_only":True,"technical_draft_created":False,"can_book":False}

def draft_info(args, creds, directory, deadline):
    """Summarize a seller-owned existing Ozon draft without making one."""
    import re
    draft=int(_id(args["draft_id"]))
    raw,stamp=dev.fetch("ozon_post_v2_draft_create_info",{"draft_id":draft},creds,directory,deadline)
    status=raw.get("status")
    if status not in ("SUCCESS","IN_PROGRESS","FAILED","UNSPECIFIED"):
        raise ValueError("Unknown provider draft status")
    errors=raw.get("errors")
    if errors is not None and not isinstance(errors,list):
        raise ValueError("Invalid provider draft errors")
    problems=[]
    for entry in errors or []:
        if not isinstance(entry,dict):
            raise ValueError("Invalid provider draft error")
        for reason in entry.get("error_reasons",[]) or []:
            if isinstance(reason,str) and re.fullmatch(r"[A-Z0-9_]{1,100}",reason) and reason!="UNSPECIFIED":
                problems.append(reason)
    if status!="SUCCESS":
        return {"tool":"ozon_supply_draft_info","draft_id":str(draft),
                "status":"pending" if status=="IN_PROGRESS" else "draft_unavailable",
                "provider_status":status,"error_reasons":sorted(set(problems)),
                "items":[],"complete":False,"next_cursor":None,
                "source":"/v2/draft/create/info","data_as_of":stamp,"observed_at":market_history.utc(),
                "account_id":market_history.scope("ozon",creds),"read_only":True,"technical_draft_created":False}
    clusters=raw.get("clusters")
    if not isinstance(clusters,list) or not clusters:
        raise ValueError("Draft clusters are unavailable")
    rows=[]
    seen=set()
    for cluster in clusters:
        if not isinstance(cluster,dict) or not isinstance(cluster.get("warehouses"),list):
            raise ValueError("Invalid draft cluster")
        cid=_id(cluster.get("macrolocal_cluster_id"),provider=True)
        kind=cluster.get("supply_type")
        if kind not in ("DIRECT","CROSSDOCK","MULTI_CLUSTER"):
            raise ValueError("Draft supply type is unknown")
        for entry in cluster["warehouses"]:
            storage=entry.get("storage_warehouse") if isinstance(entry,dict) else None
            if not isinstance(storage,dict):
                raise ValueError("Invalid draft warehouse")
            wid=_id(storage.get("warehouse_id"),provider=True)
            if (cid,wid) in seen:
                raise ValueError("Duplicate draft warehouse")
            seen.add((cid,wid))
            availability=entry.get("availability_status")
            if not isinstance(availability,dict):
                availability={}
            def code(value):
                return value if isinstance(value,str) and re.fullmatch(r"[A-Z0-9_]{1,100}",value) else None
            rows.append({"macrolocal_cluster_id":cid,"cluster_name":cluster.get("cluster_name"),
                         "supply_scheme":kind,"storage_warehouse_id":wid,"storage_warehouse_name":storage.get("name"),
                         "availability_state":code(availability.get("state")),
                         "invalid_reason":code(availability.get("invalid_reason")),
                         "bundle_id":entry.get("bundle_id") if isinstance(entry.get("bundle_id"),str) else None})
    rows.sort(key=lambda x:(int(x["macrolocal_cluster_id"]),int(x["storage_warehouse_id"])))
    offset,limit=args.get("offset",0),args.get("limit",50)
    cursor=offset+limit if offset+limit<len(rows) else None
    return dev.public({"tool":"ozon_supply_draft_info","draft_id":str(draft),"status":"partial" if errors else "ready",
            "provider_status":status,"error_reasons":sorted(set(problems)),"items":rows[offset:offset+limit],
            "total_warehouses":len(rows),"complete":not errors and cursor is None,"next_cursor":cursor,
            "source":"/v2/draft/create/info","data_as_of":stamp,"observed_at":market_history.utc(),
            "account_id":market_history.scope("ozon",creds),"timezone":"UTC",
            "source_issues":[{"source":"/v2/draft/create/info","status":"draft_has_errors"}] if errors else [],
            "read_only":True,"technical_draft_created":False})
