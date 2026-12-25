"""Validated, owner-approved changes to one Ozon card.

This module prepares and verifies an operation. It never sends a write itself.
"""
import hashlib
import http.client
import ipaddress
import json
import os
from pathlib import Path
import re
import socket
import ssl
import struct
import subprocess
import sys
import time
from urllib.parse import urlsplit

if __name__ == "__main__":
    sys.path.insert(0,str(Path(__file__).resolve().parent))
import ozon_development


MAX_IMAGE = 10_000_000
MAX_IMAGES = 30
REVISION = re.compile(r"^[0-9a-f]{64}$")
OZON_IMAGE_HOST = re.compile(r"^(?:ir(?:-[0-9]+)?|cdn[0-9]*)\.ozone\.ru$")
LABELS = frozenset(("id", "complex_id", "values"))


class CardConflict(ValueError):
    def __init__(self, revision):
        super().__init__("Карточка изменилась. Получите новый снимок и предпросмотр.")
        self.revision = revision


def selector(args):
    names = [name for name in ("article", "product_id", "sku") if name in args]
    if len(names) != 1:
        raise ValueError("Выберите один артикул, product_id или SKU.")
    return {names[0]: args[names[0]]}


def approved_host(host):
    configured = {part.strip().casefold() for part in os.environ.get("OZON_APPROVED_MEDIA_HOSTS", "").split(",") if part.strip()}
    return bool(OZON_IMAGE_HOST.fullmatch(host) or host in configured)


def _dimensions(data):
    if data.startswith(b"\x89PNG\r\n\x1a\n") and len(data) >= 24 and data[12:16] == b"IHDR":
        return "png", *struct.unpack(">II", data[16:24])
    if data[:2] == b"\xff\xd8":
        index = 2
        while index+4 <= len(data):
            if data[index] != 0xff:
                raise ValueError("JPEG format is invalid")
            while index < len(data) and data[index] == 0xff:
                index += 1
            if index >= len(data):
                break
            marker = data[index]
            index += 1
            if marker in (0xd8, 0xd9, 0x01) or 0xd0 <= marker <= 0xd7:
                continue
            if index+2 > len(data):
                break
            length = int.from_bytes(data[index:index+2], "big")
            if length < 2 or index+length > len(data):
                break
            if marker in (0xc0, 0xc1, 0xc2, 0xc3, 0xc5, 0xc6, 0xc7, 0xc9, 0xca, 0xcb, 0xcd, 0xce, 0xcf):
                if length < 7:
                    break
                height, width = struct.unpack(">HH", data[index+3:index+7])
                return "jpeg", width, height
            index += length
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        kind = data[12:16]
        if kind == b"VP8X":
            return "webp", int.from_bytes(data[24:27],"little")+1, int.from_bytes(data[27:30],"little")+1
        if kind == b"VP8L" and data[20] == 0x2f:
            word = int.from_bytes(data[21:25], "little")
            return "webp", (word & 0x3fff)+1, ((word >> 14) & 0x3fff)+1
        if kind == b"VP8 " and data[23:26] == b"\x9d\x01\x2a":
            width, height = struct.unpack("<HH", data[26:30])
            return "webp", width & 0x3fff, height & 0x3fff
    raise ValueError("Не удалось подтвердить формат и размеры изображения.")


def inspect_image(url, deadline):
    """Fetch a public image over verified TLS without redirects or DNS rebinding."""
    if ozon_development.safe_url(url) != url:
        raise ValueError("Нужна публичная HTTPS-ссылка без подписи и параметров.")
    parsed = urlsplit(url)
    host = parsed.hostname.casefold()
    if not approved_host(host):
        raise ValueError("Хранилище изображений не включено в разрешённый список.")
    addresses = {row[4][0] for row in socket.getaddrinfo(host,443,type=socket.SOCK_STREAM)}
    if not addresses or any(not ipaddress.ip_address(ip).is_global for ip in addresses):
        raise ValueError("Адрес изображения не является публичным.")
    remaining = deadline-time.monotonic()
    if remaining <= 0:
        raise TimeoutError("Image verification deadline")
    address = sorted(addresses)[0]

    class Pinned(http.client.HTTPSConnection):
        def connect(self):
            sock = socket.create_connection((address,443), self.timeout)
            try:
                self.sock = ssl.create_default_context().wrap_socket(sock,server_hostname=host)
            except Exception:
                sock.close()
                raise

    connection = Pinned(host, timeout=min(10,remaining))
    try:
        connection.request("GET",parsed.path or "/",headers={"Accept":"image/jpeg,image/png"})
        with connection.getresponse() as response:
            if response.status != 200:
                raise ValueError("Изображение недоступно по HTTPS.")
            declared = response.getheader("Content-Length")
            if declared and (not declared.isdecimal() or int(declared) > MAX_IMAGE):
                raise ValueError("Размер изображения превышает допустимый.")
            count, head, sha = 0, bytearray(), hashlib.sha256()
            while True:
                if time.monotonic() >= deadline:
                    raise TimeoutError("Image verification deadline")
                block = response.read(min(65536,MAX_IMAGE+1-count))
                if not block:
                    break
                count += len(block)
                if count > MAX_IMAGE:
                    raise ValueError("Размер изображения превышает допустимый.")
                sha.update(block)
                if len(head) < 262144:
                    head.extend(block[:262144-len(head)])
            if declared and count != int(declared):
                raise ValueError("Загрузка изображения оборвалась.")
            fmt, width, height = _dimensions(head)
            if fmt not in ("jpeg","png"):
                raise ValueError("Ozon принимает фотографии в формате JPEG или PNG.")
            if not (200 <= width <= 7680 and 200 <= height <= 7680):
                raise ValueError("Размеры изображения вне допустимого диапазона.")
            return {"url":url, "sha256":sha.hexdigest(), "bytes":count,
                    "format":fmt, "width_px":width, "height_px":height}
    finally:
        connection.close()


def inspect_images(urls,deadline):
    """Keep DNS and HTTP stalls outside the portal worker."""
    if not isinstance(urls,list) or not 1<=len(urls)<=MAX_IMAGES+1:
        raise ValueError("Некорректный список изображений.")
    remaining=deadline-time.monotonic()
    if remaining<=0:
        raise TimeoutError("Image verification deadline")
    env={"PATH":os.defpath,"PYTHONDONTWRITEBYTECODE":"1"}
    for name in ("OZON_APPROVED_MEDIA_HOSTS","SSL_CERT_FILE","SSL_CERT_DIR","SYSTEMROOT","WINDIR"):
        if name in os.environ:
            env[name]=os.environ[name]
    try:
        result=subprocess.run([sys.executable,"-I","-B",str(Path(__file__).resolve()),"--inspect"],
            input=json.dumps({"urls":urls,"timeout":remaining},ensure_ascii=False).encode(),
            stdout=subprocess.PIPE,stderr=subprocess.DEVNULL,timeout=remaining,env=env,check=False)
    except subprocess.TimeoutExpired:
        raise TimeoutError("Image verification deadline") from None
    if result.returncode or len(result.stdout)>MAX_IMAGES*4096:
        raise ValueError("Не удалось проверить изображения.")
    data=json.loads(result.stdout)
    if not isinstance(data,list) or len(data)!=len(urls) or any(
            not isinstance(entry,dict) or entry.get("url")!=url for entry,url in zip(data,urls)):
        raise ValueError("Результат проверки изображений неполон.")
    return data


def _snapshot(read, args):
    response = read("ozon_card_snapshot", selector(args))
    rows = response.get("items")
    if not isinstance(rows,list) or len(rows)!=1 or not isinstance(rows[0],dict):
        raise ValueError("Не удалось получить карточку Ozon.")
    row = rows[0]
    if not row.get("media_reorder_ready") or not REVISION.fullmatch(str(row.get("revision",""))):
        raise ValueError("Полный состав изображений не подтверждён.")
    if row["revision"] != args["expected_revision"]:
        raise CardConflict(row["revision"])
    return row


def _historic(read, args, revision):
    cursor = 0
    for _ in range(50):
        data = read("ozon_card_history", dict(selector(args),limit=100,offset=cursor))
        rows = data.get("items")
        if not isinstance(rows,list):
            raise ValueError("История карточки недоступна.")
        matches = [r for r in rows if r.get("revision")==revision]
        if matches:
            if len(matches)!=1 or not matches[0].get("media_reorder_ready"):
                raise ValueError("Исторический состав изображений неполон.")
            return matches[0]
        following = data.get("next_cursor")
        if following is None:
            raise ValueError("Снимок отсутствует в истории товара.")
        if type(following) is not int or following <= cursor:
            raise ValueError("Некорректный курсор истории.")
        cursor = following
    raise ValueError("История превышает лимит поиска.")


def _attrs(read, card, changes):
    if not isinstance(changes,list) or not 1 <= len(changes) <= 50:
        raise ValueError("Укажите от 1 до 50 характеристик.")
    response = read("market_api_read", {"operation_id":"ozon_category_attributes", "input":{"body":{
        "description_category_id":card["description_category_id"], "type_id":card["type_id"],"language":"RU"}}})
    definitions = response.get("data",{}).get("result")
    if response.get("http_status")!=200 or not isinstance(definitions,list):
        raise ValueError("Справочник характеристик категории недоступен.")
    mapped = {}
    for entry in definitions:
        ident = entry.get("id") if isinstance(entry,dict) else None
        if type(ident) is not int or ident in mapped:
            raise ValueError("Справочник характеристик неоднозначен.")
        mapped[ident] = entry
    definitions = mapped
    current = {a.get("id"):a for a in card.get("attributes") or [] if isinstance(a,dict) and a.get("complex_id",0)==0}
    result, before, names = [], [], set()
    for attr in changes:
        if not isinstance(attr,dict) or set(attr)-LABELS or not {"id","values"} <= set(attr):
            raise ValueError("Некорректная характеристика.")
        ident = attr["id"]
        definition = definitions.get(ident)
        label = str(definition.get("name","")).strip().casefold() if definition else ""
        if (type(ident) is not int or ident<=0 or ident in names or ident in (8229,9024,9048) or
                attr.get("complex_id",0)!=0 or not definition or definition.get("attribute_complex_id",0)!=0 or
                definition.get("is_aspect") is not False or
                label in ("артикул","артикул продавца","категория","категория товара","тип товара",
                          "штрихкод","штрих-код","штрихкод товара","barcode","sku","цена","остаток") or "видео" in label):
            raise ValueError("Характеристика неоднозначна, комплексная или меняет идентичность.")
        values = attr["values"]
        if not isinstance(values,list) or not 1<=len(values)<=30:
            raise ValueError("Укажите значения характеристики.")
        clean = []
        for value in values:
            if (not isinstance(value,dict) or set(value)-{"dictionary_value_id","value"} or
                    not isinstance(value.get("value"),str) or not value["value"].strip() or len(value["value"])>8192):
                raise ValueError("Некорректное значение характеристики.")
            if ozon_development.public(value["value"])!=value["value"]:
                raise ValueError("Подписанные и приватные ссылки нельзя передавать в характеристиках.")
            dictionary_id = value.get("dictionary_value_id",0)
            if type(dictionary_id) is not int or dictionary_id < 0:
                raise ValueError("Некорректное значение справочника.")
            if definition.get("dictionary_id"):
                if not dictionary_id:
                    raise ValueError("Для характеристики требуется значение справочника.")
                found = read("market_api_read",{"operation_id":"ozon_search_attributes_dictionary","input":{"body":{
                    "attribute_id":ident, "description_category_id":card["description_category_id"],
                    "type_id":card["type_id"],"limit":100,"value":value["value"]}}})
                options = found.get("data",{}).get("result")
                if (found.get("http_status")!=200 or not isinstance(options,list) or
                        not any(x.get("id")==dictionary_id and x.get("value")==value["value"] for x in options if isinstance(x,dict))):
                    raise ValueError("Значение справочника Ozon не подтверждено.")
            elif dictionary_id:
                raise ValueError("Для этой характеристики справочное значение не подтверждено.")
            clean.append({"dictionary_value_id":dictionary_id, "value":value["value"]})
        names.add(ident)
        result.append({"id":ident,"complex_id":0,"values":clean})
        before.append({"id":ident,"name":definition.get("name"),
                       "values":(current.get(ident) or {}).get("values")})
    return result, before


def preview(read, action, args, *, inspect=None, deadline=None):
    if not REVISION.fullmatch(str(args.get("expected_revision",""))):
        raise ValueError("Нужна актуальная revision карточки.")
    card = _snapshot(read,args)
    item = {"offer_id":card["offer_id"]}
    if action in ("media","restore"):
        source = _historic(read,args,args["restore_revision"])["media"] if action=="restore" else args
        primary, images = source.get("primary_image"), source.get("images")
        if (not isinstance(primary,str) or not isinstance(images,list) or len(images)>MAX_IMAGES-1 or
                any(not isinstance(x,str) for x in images) or len(set([primary,*images]))!=len(images)+1):
            raise ValueError("Укажите одно главное и неповторяющиеся дополнительные изображения.")
        item.update(primary_image=primary,images=images,color_image=card["media"]["color_image"])
        deadline = deadline or time.monotonic()+45
        urls=[primary,*images,*([item["color_image"]] if item.get("color_image") else [])]
        checked = [inspect(url,deadline) for url in urls] if inspect else inspect_images(urls,deadline)
        before, after, operation = card["media"], item, "ozon_post_v2_product_pictures_import"
        warnings = ["Изображения повторно проверяются перед отправкой. Модерация и публикация требуют отдельной проверки.",
                    "Правила формата и геометрии могут зависеть от категории Ozon."]
    elif action=="attributes":
        if not isinstance(card.get("attributes"),list):
            raise ValueError("Текущие характеристики не подтверждены.")
        clean, before = _attrs(read,card,args["attributes"])
        item["attributes"] = clean
        after, checked, operation = clean, [], "ozon_update_characteristics"
        warnings = ["Изменяются только перечисленные характеристики. Модерацию нужно проверить после отправки."]
    else:
        raise ValueError("Неизвестное действие с карточкой.")
    preserved={"name":card["name"], "description_category_id":card["description_category_id"],
               "type_id":card["type_id"], "dimensions":card["dimensions"], "barcodes":card["barcodes"]}
    if action=="attributes" and any(str(a.get("name","")).casefold().strip()=="название" for a in before):
        preserved.pop("name")
    proposal = {"marketplace":"ozon", "action":action, "operation_id":operation,
                "input":{"body":{"items":[item]}}, "targets":[{k:card[k] for k in ("offer_id","product_id","sku_candidates")}],
                "expected_revision":card["revision"], "before":before, "after":after,
                "preserved":preserved,
                "media_evidence":checked, "warnings":warnings, "source_issues":response_issues(card),
                "requires_user_confirmation":True, "publication_status":"not_sent"}
    return proposal


def response_issues(card):
    issues = []
    if card.get("description") is None:
        issues.append("Описание отдельно не подтверждено")
    if card.get("videos") is None:
        issues.append("Видео отдельно не подтверждено")
    return issues


def task_status(read, preview, outcome):
    """Read an import task without treating an acknowledgement as publication."""
    data = outcome.get("data") if isinstance(outcome,dict) else None
    data = data if isinstance(data,dict) else {}
    nested = data.get("result")
    task = (nested if isinstance(nested,dict) else data).get("task_id")
    if isinstance(task,str) and task.isascii() and task.isdecimal():
        task=int(task)
    if type(task) is not int or not 0<task<2**63:
        return {"status":"unknown","reason":"task_id_not_returned"}
    response=read("ozon_product_import_info",{"body":{"task_id":task}})
    if response.get("http_status")!=200 or not isinstance(response.get("data"),dict):
        return {"status":"unknown","task_id":str(task),"reason":"task_status_unavailable",
                "http_status":response.get("http_status")}
    data=response["data"]
    result=data.get("result",data)
    items=result.get("items") if isinstance(result,dict) else None
    target=preview["targets"][0]
    if not isinstance(items,list):
        return {"status":"unknown","task_id":str(task),"reason":"task_response_invalid"}
    matches=[item for item in items if isinstance(item,dict) and item.get("offer_id")==target["offer_id"]]
    if len(matches)!=1 or (matches[0].get("product_id") not in (None,0,"0") and
                           str(matches[0]["product_id"])!=target["product_id"]):
        return {"status":"unknown","task_id":str(task),"reason":"task_product_unconfirmed"}
    item=matches[0]
    status=item.get("status")
    if status not in ("pending","imported","failed","skipped","moderating"):
        status="unknown"
    errors=[]
    for error in item.get("errors",[]) if isinstance(item.get("errors",[]),list) else []:
        if isinstance(error,dict):
            # Messages may contain arbitrary marketplace/user text. Return stable codes only.
            safe={k:v for k,v in error.items() if k in ("code","field") and
                  isinstance(v,str) and re.fullmatch(r"[A-Za-z0-9_.-]{1,80}",v)}
            if safe:
                errors.append(safe)
    return {"status":status,"task_id":str(task),"errors":errors[:30]}


def media_status(read, card):
    """Compare the separately documented pictures endpoint to the current card."""
    response=read("ozon_check_image_uploading_status",{"body":{"product_id":[card["product_id"]]}})
    if response.get("http_status")!=200 or not isinstance(response.get("data"),dict):
        return {"status":"unknown","reason":"pictures_read_unavailable",
                "http_status":response.get("http_status")}
    items=response["data"].get("items")
    if not isinstance(items,list) or len(items)!=1 or str(items[0].get("product_id"))!=card["product_id"]:
        return {"status":"unknown","reason":"pictures_response_invalid"}
    item=items[0]
    if any(not isinstance(item.get(k),list) for k in ("primary_photo","photo","color_photo","errors")):
        return {"status":"unknown","reason":"pictures_response_invalid"}
    if item["errors"]:
        return {"status":"rejected","reason":"provider_image_errors","error_count":len(item["errors"])}
    media=card["media"]
    matches=(item["primary_photo"]==[media["primary_image"]] and item["photo"]==media["images"] and
             item["color_photo"]==([media["color_image"]] if media.get("color_image") else []))
    return {"status":"current_matches" if matches else "pending","current_state_matches":matches}


def verify(preview, card):
    """Compare current seller data and moderation, without attributing causality."""
    targets = preview.get("targets")
    if not isinstance(targets,list) or len(targets)!=1:
        raise ValueError("Unexpected proposal targets")
    target = targets[0]
    if any(card.get(k)!=target.get(k) for k in ("offer_id","product_id","sku_candidates")):
        return {"status":"conflict","reason":"product_identity_changed","causality_confirmed":False}
    if not card.get("media_reorder_ready"):
        return {"status":"unknown","reason":"snapshot_incomplete","causality_confirmed":False}
    preserved = preview.get("preserved",{})
    changed = [key for key,value in preserved.items() if card.get(key)!=value]
    if changed:
        return {"status":"partially_verified","reason":"other_fields_changed",
                "fields":changed,"causality_confirmed":False}
    if preview.get("action") in ("media","restore"):
        expected = preview.get("after",{})
        actual = card.get("media",{})
        match = (actual.get("primary_image")==expected.get("primary_image") and
                 actual.get("images")==expected.get("images") and
                 (actual.get("color_image") or "")==(expected.get("color_image") or ""))
    elif preview.get("action")=="attributes":
        current = {a.get("id"):a for a in card.get("attributes") or []
                   if isinstance(a,dict) and a.get("complex_id",0)==0}
        match = all((current.get(a["id"]) or {}).get("values")==a["values"] for a in preview.get("after",[]))
    else:
        raise ValueError("Unknown proposal action")
    moderation = card.get("moderation")
    status = moderation.get("moderate_status") if isinstance(moderation,dict) else None
    validation = moderation.get("validation_status") if isinstance(moderation,dict) else None
    if status in ("rejected","failed","declined") or validation in ("failed","error"):
        state, reason = "rejected", "provider_moderation_rejected"
    elif not match:
        state, reason = "pending", "current_state_differs"
    elif status=="approved" and validation=="success":
        state, reason = "verified", "current_state_and_moderation_match"
    else:
        state, reason = "pending_moderation", "moderation_not_confirmed"
    return {"status":state,"reason":reason,"current_state_matches":match,
            "moderation_status":status,"validation_status":validation,
            "visibility":card.get("visibility"),"publication_status":"not_confirmed",
            "causality_confirmed":False}


if __name__ == "__main__":
    if sys.argv[1:] != ["--inspect"]:
        raise SystemExit(2)
    try:
        request=json.load(sys.stdin)
        urls,timeout=request["urls"],request["timeout"]
        if (not isinstance(urls,list) or not 1<=len(urls)<=MAX_IMAGES+1 or
                type(timeout) not in (int,float) or not 0<timeout<=60):
            raise ValueError("Invalid request")
        deadline=time.monotonic()+timeout
        print(json.dumps([inspect_image(url,deadline) for url in urls],ensure_ascii=False))
    except Exception:
        raise SystemExit(1) from None
