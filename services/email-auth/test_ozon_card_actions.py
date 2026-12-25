import copy
import json
import re
import secrets
import struct
import subprocess
import time
import unittest
from unittest.mock import patch

import market_actions
import market_catalog
import ozon_card_actions as card
import test_external_mcp_integration
import test_portal


PRIMARY = "https://ir-20.ozone.ru/p/main.jpg"
FIRST = "https://ir-20.ozone.ru/p/one.jpg"
SECOND = "https://ir-20.ozone.ru/p/two.jpg"
REVISION = "a"*64


def snapshot():
    return {"offer_id":"300020", "product_id":"101", "sku_candidates":["900"], "revision":REVISION,
            "name":"Светильник", "description_category_id":10, "type_id":20,
            "dimensions":{"height":300,"width":200,"depth":200,"dimension_unit":"mm","weight":400,"weight_unit":"g"},
            "barcodes":["100"],"attributes":[{"id":42,"complex_id":0,
                "values":[{"dictionary_value_id":2,"value":"Красный"}]}],
            "media":{"primary_image":PRIMARY,"images":[FIRST,SECOND],"color_image":""},
            "media_reorder_ready":True, "description":None, "videos":None,
            "moderation":{"moderate_status":"approved","validation_status":"success"},
            "visibility":{"visible":True}}


def image(url,deadline):
    return {"url":url,"sha256":"f"*64,"bytes":1024,"format":"jpeg","width_px":800,"height_px":800}


def reader_factory(state):
    def read(name,args):
        if name=="ozon_card_snapshot":
            return {"items":[copy.deepcopy(state)]}
        if name=="ozon_card_history":
            return {"items":[copy.deepcopy(state)],"next_cursor":None}
        if name=="market_api_read" and args["operation_id"]=="ozon_category_attributes":
            return {"http_status":200,"data":{"result":[
                {"id":42,"name":"Материал","attribute_complex_id":0,"dictionary_id":1,"is_aspect":False},
                {"id":43,"name":"Видео: ссылка","attribute_complex_id":0,"dictionary_id":0,"is_aspect":False},
                {"id":44,"name":"Категория товара","attribute_complex_id":0,"dictionary_id":0,"is_aspect":False},
                {"id":45,"name":"Цвет","attribute_complex_id":0,"dictionary_id":0,"is_aspect":True},
                {"id":8229,"name":"Тип","attribute_complex_id":0,"dictionary_id":0,"is_aspect":False},
                {"id":9048,"name":"Объединение","attribute_complex_id":0,"dictionary_id":0,"is_aspect":False}]}}
        if name=="market_api_read" and args["operation_id"]=="ozon_search_attributes_dictionary":
            return {"http_status":200,"data":{"result":[{"id":3,"value":"Белый"}]}}
        raise AssertionError(name)
    return read


class OzonCardPreparationTests(unittest.TestCase):
    def test_media_reorder_exact_diff_and_mod_state(self):
        state=snapshot()
        args={"article":"300020","expected_revision":REVISION,
              "primary_image":FIRST,"images":[PRIMARY,SECOND]}
        result=card.preview(reader_factory(state),"media",args,inspect=image)
        self.assertEqual(result["input"]["body"]["items"],[{"offer_id":"300020",
            "primary_image":FIRST,"images":[PRIMARY,SECOND],"color_image":""}])
        self.assertEqual(result["before"]["primary_image"],PRIMARY)
        self.assertEqual(result["preserved"]["barcodes"],["100"])
        self.assertEqual(len(result["media_evidence"]),3)
        self.assertEqual(result["publication_status"],"not_sent")
        self.assertEqual(card.verify(result,state)["status"],"pending")
        state["media"]={"primary_image":FIRST,"images":[PRIMARY,SECOND],"color_image":""}
        self.assertEqual(card.verify(result,state)["status"],"verified")
        state["moderation"]["moderate_status"]="pending"
        self.assertEqual(card.verify(result,state)["status"],"pending_moderation")
        state["barcodes"]=["OTHER"]
        self.assertEqual(card.verify(result,state)["status"],"partially_verified")

    def test_stale_partial_or_ambiguous_identity_fails_before_image_fetch(self):
        state=snapshot()
        args={"article":"300020","expected_revision":REVISION,"primary_image":FIRST,"images":[PRIMARY,SECOND]}
        for change in ({"revision":"b"*64},{"media_reorder_ready":False}):
            sample=dict(state,**change)
            with patch("ozon_card_actions.inspect_image") as fetch:
                with self.assertRaises(ValueError):
                    card.preview(reader_factory(sample),"media",args)
                fetch.assert_not_called()
        with self.assertRaises(ValueError):
            card.preview(reader_factory(state),"media",dict(args,sku="900"),inspect=image)
        with self.assertRaises(ValueError):
            card.preview(reader_factory(state),"media",dict(args,images=[FIRST]),inspect=image)
        with self.assertRaises(card.CardConflict) as conflict:
            card.preview(reader_factory(dict(state,revision="b"*64)),"media",args,inspect=image)
        self.assertEqual(conflict.exception.revision,"b"*64)

    def test_dictionary_values_are_checked_and_video_identity_blocked(self):
        args={"article":"300020","expected_revision":REVISION,
              "attributes":[{"id":42,"values":[{"dictionary_value_id":3,"value":"Белый"}]}]}
        out=card.preview(reader_factory(snapshot()),"attributes",args)
        self.assertEqual(out["before"][0]["values"][0]["value"],"Красный")
        self.assertEqual(out["after"][0]["values"][0]["value"],"Белый")
        self.assertNotIn("images",out["input"]["body"]["items"][0])
        for ident in (43,44,45,8229,9024,9048):
            wrong=copy.deepcopy(args);wrong["attributes"][0]["id"]=ident
            with self.assertRaises(ValueError):
                card.preview(reader_factory(snapshot()),"attributes",wrong)
        no_aspect=copy.deepcopy(args)
        def incomplete_dictionary(name,params):
            result=reader_factory(snapshot())(name,params)
            if name=='market_api_read' and params['operation_id']=='ozon_category_attributes':
                del result['data']['result'][0]['is_aspect']
            return result
        with self.assertRaises(ValueError):
            card.preview(incomplete_dictionary,"attributes",no_aspect)
        wrong=copy.deepcopy(args);wrong["attributes"][0]["values"][0]["dictionary_value_id"]=999
        with self.assertRaises(ValueError):
            card.preview(reader_factory(snapshot()),"attributes",wrong)

    def test_pinned_image_fetch_rejects_unsafe_hosts_without_connecting(self):
        for url in ("http://example.org/a.jpg","https://127.0.0.1/a.jpg",
                    "https://example.org/a.jpg?token=secret","https://example.org/a.jpg"):
            with patch("socket.create_connection") as connect:
                with self.assertRaises(ValueError):
                    card.inspect_image(url,999999999)
                connect.assert_not_called()
        fake_png=b"\x89PNG\r\n\x1a\n"+b"\x00\x00\x00\rIHDR"+struct.pack(">II",800,600)
        self.assertEqual(card._dimensions(fake_png),("png",800,600))
        with self.assertRaises(ValueError):
            card._dimensions(b"not an image")
        with patch("ozon_card_actions.subprocess.run",side_effect=subprocess.TimeoutExpired("fixture",1)):
            with self.assertRaises(TimeoutError):
                card.inspect_images([PRIMARY],time.monotonic()+1)


class OzonScopedGatewayTests(unittest.TestCase):
    setUp = test_portal.Tests.setUp
    tearDown = test_portal.Tests.tearDown
    request = test_portal.Tests.request
    mcp = test_external_mcp_integration.ExternalMCPIntegrationTests.mcp

    def call(self,token,name,args):
        value=json.loads(self.mcp({'jsonrpc':'2.0','id':1,'method':'tools/call',
                                   'params':{'name':name,'arguments':args}},token)['body'])
        if "error" in value:
            return value["error"]
        return json.loads(value["result"]["content"][0]["text"])

    def prepare(self):
        self.env=patch.dict("os.environ",{"SIDZEN_OZON_DEVELOPMENT_WRITE":"1"})
        self.env.start();self.addCleanup(self.env.stop)
        self.imagepatch=patch("ozon_card_actions.inspect_images",
                              side_effect=lambda urls,deadline:[image(url,deadline) for url in urls])
        self.imagepatch.start();self.addCleanup(self.imagepatch.stop)
        self.vault.save("ozon",{"client_id":"123","api_key":"synthetic"})
        self.key,self.token=self.app.external_keys.create("content",secrets.token_urlsafe(16),self.now,"catalog_ozon_content")
        self.state=snapshot()
        self.task_state="imported"
        self.image_errors=[]
        self.writes=[]
        def gateway(operation,args,creds):
            if operation=="ozon_card_snapshot":
                return {"items":[copy.deepcopy(self.state)]}
            if operation=="market_api_read" and args["operation_id"]=="ozon_post_v1_roles":
                return {"http_status":200,"data":{"roles":[{"methods":["/v2/product/pictures/import",
                                                                           "/v1/product/attributes/update"]}]}}
            if operation=="market_api_read" and args["operation_id"]=="ozon_product_import_info":
                return {"http_status":200,"data":{"result":{"items":[{"offer_id":"300020",
                            "product_id":101,"status":self.task_state,"errors":[]}]}}}
            if operation=="market_api_read" and args["operation_id"]=="ozon_check_image_uploading_status":
                media=self.state["media"]
                return {"http_status":200,"data":{"items":[{"product_id":101,
                            "primary_photo":[media["primary_image"]],"photo":media["images"],
                            "color_photo":[media["color_image"]] if media["color_image"] else [],
                            "errors":self.image_errors}]}}
            if operation=="market_api_read":
                return reader_factory(self.state)(operation,args)
            self.assertEqual(operation,"market_api_propose")
            self.writes.append(args)
            return {"operation_status":"accepted","http_status":200,"data":{"task_id":123}}
        self.app.gateway=gateway
        self.args={"article":"300020","expected_revision":REVISION,
                   "primary_image":FIRST,"images":[PRIMARY,SECOND],"request_id":secrets.token_urlsafe(16)}
        self.result=self.call(self.token,"ozon_card_media_update",self.args)
        self.assertEqual(self.result["status"],"pending",self.result)

    def approve_fields(self):
        page=self.request("/settings/catalog")["body"]
        match=re.search(r'name="confirm_token" value="([A-Za-z0-9_-]+)"',page)
        self.assertIsNotNone(match)
        preview=self.result["preview"]
        return {"action":"approve","pid":self.result["proposal_id"],"csrf":self.csrf,
                "confirm":"yes","rights":"yes","confirm_token":match.group(1),
                "fingerprint":market_actions.fingerprint(preview["operation_id"],preview["input"])}

    def test_capability_disabled_by_default_and_separate_scopes(self):
        with patch.dict("os.environ",{},clear=False):
            import os
            os.environ.pop("SIDZEN_OZON_DEVELOPMENT_WRITE",None)
            with self.assertRaises(ValueError):
                self.app.external_keys.create("disabled",secrets.token_urlsafe(16),self.now,"catalog_ozon_content")
        self.prepare()
        _,read=self.app.external_keys.create("read",secrets.token_urlsafe(16),self.now,"marketplaces")
        self.assertEqual(self.call(read,"ozon_card_media_update",self.args)["code"],-32602)
        self.assertEqual(self.call(self.token,"market_price_promo_propose",{})["code"],-32602)
        self.assertEqual(self.call(self.token,"ozon_card_media_update",self.args)["proposal_id"],
                         self.result["proposal_id"])
        self.assertFalse(self.writes)

    def test_preview_token_single_send_and_state_readback(self):
        self.prepare()
        form=self.approve_fields()
        bad=dict(form,confirm_token=secrets.token_urlsafe(32))
        self.assertIn("409",self.request("/settings/catalog","POST",bad)["status"])
        self.assertFalse(self.writes)
        self.assertIn("303",self.request("/settings/catalog","POST",form)["status"])
        self.assertEqual(len(self.writes),1)
        self.assertIn("409",self.request("/settings/catalog","POST",form)["status"])
        self.assertEqual(len(self.writes),1)
        result=self.call(self.token,"ozon_card_update_status",{"proposal_id":self.result["proposal_id"]})
        self.assertEqual(result["verification"]["status"],"pending")
        self.state["media"]={"primary_image":FIRST,"images":[PRIMARY,SECOND],"color_image":""}
        result=self.call(self.token,"ozon_card_update_status",{"proposal_id":self.result["proposal_id"]})
        self.assertEqual(result["verification"]["status"],"verified")
        self.assertEqual(result["verification"]["provider_task"]["status"],"imported")
        self.assertEqual(result["verification"]["pictures"]["status"],"current_matches")
        self.assertFalse(result["verification"]["causality_confirmed"])

    def test_import_and_picture_failures_never_look_verified(self):
        self.prepare()
        self.assertIn("303",self.request("/settings/catalog","POST",self.approve_fields())["status"])
        self.state["media"]={"primary_image":FIRST,"images":[PRIMARY,SECOND],"color_image":""}
        self.task_state="pending"
        status=self.call(self.token,"ozon_card_update_status",{"proposal_id":self.result["proposal_id"]})
        self.assertEqual(status["verification"]["status"],"partially_verified")
        self.task_state="failed"
        status=self.call(self.token,"ozon_card_update_status",{"proposal_id":self.result["proposal_id"]})
        self.assertEqual(status["verification"]["status"],"rejected")
        self.task_state="imported"
        self.image_errors=[{"code":"bad_image"}]
        status=self.call(self.token,"ozon_card_update_status",{"proposal_id":self.result["proposal_id"]})
        self.assertEqual(status["verification"]["status"],"rejected")
        self.assertEqual(len(self.writes),1)

    def test_changed_card_key_or_feature_blocks_send(self):
        self.prepare()
        form=self.approve_fields()
        self.state["revision"]="b"*64
        self.assertIn("409",self.request("/settings/catalog","POST",form)["status"])
        self.assertFalse(self.writes)
        self.state["revision"]=REVISION
        self.vault.save("ozon",{"client_id":"123","api_key":"different"})
        self.assertIn("409",self.request("/settings/catalog","POST",form)["status"])
        self.assertFalse(self.writes)

    def test_expired_token_cannot_be_used(self):
        self.prepare()
        form=self.approve_fields()
        self.now+=901
        with self.assertRaises(market_actions.ActionError):
            market_actions.Store(self.app).decision(self.result["proposal_id"],"approve",form)
        self.assertFalse(self.writes)

    def test_unknown_dispatch_cannot_be_replayed(self):
        self.prepare()
        form=self.approve_fields()
        old=self.app.gateway
        def uncertain(op,args,creds):
            if op=="market_api_propose":
                self.writes.append(args)
                raise TimeoutError()
            return old(op,args,creds)
        self.app.gateway=uncertain
        self.assertIn("303",self.request("/settings/catalog","POST",form)["status"])
        self.assertEqual(self.call(self.token,"market_api_status",{"proposal_id":self.result["proposal_id"]})["status"],"unknown")
        self.assertIn("409",self.request("/settings/catalog","POST",form)["status"])
        self.assertEqual(len(self.writes),1)

    def test_batch_prices_are_scoped_idempotent_and_report_each_item(self):
        self.prepare()
        _,token=self.app.external_keys.create("prices",secrets.token_urlsafe(16),self.now,"catalog_ozon_prices")
        def prices(operation,args,creds):
            if operation=="market_api_read":
                op=args["operation_id"]
                if op=="ozon_post_v1_roles":
                    return {"http_status":200,"data":{"roles":[{"methods":["/v1/product/import/prices"]}]}}
                body=args["input"]["body"]
                ident=int(body["product_id"][0] if op=="ozon_product_info_list" else body["filter"]["product_id"][0])
                if ident==102:
                    raise ValueError("synthetic provider error")
                if op=="ozon_product_info_list":
                    return {"http_status":200,"data":{"items":[{"id":ident,"offer_id":"300020","name":"Lamp",
                            "sku":900,"sources":[{"sku":900,"source":"fbo"}]}]}}
                return {"http_status":200,"data":{"items":[{"product_id":ident,"price":{"price":2400,
                                         "min_price":2000,"currency_code":"RUB"}}]}}
            self.writes.append(args)
            return {"operation_status":"accepted"}
        self.app.gateway=prices
        args={"items":[{"product_id":"101","price":"2990","currency":"RUB"},
                       {"product_id":"102","price":"2490","currency":"RUB"}],
              "request_id":secrets.token_urlsafe(16)}
        result=self.call(token,"ozon_price_update",args)
        self.assertEqual(result["status"],"partial")
        self.assertEqual([x["status"] for x in result["items"]],["pending","action_unavailable"])
        target=result["items"][0]["preview"]["targets"][0]
        self.assertEqual((target["offer_id"],target["sku_candidates"]),("300020",["900"]))
        repeated=self.call(token,"ozon_price_update",args)
        self.assertEqual(repeated["items"][0]["proposal_id"],result["items"][0]["proposal_id"])
        changed=copy.deepcopy(args);changed["items"][0]["price"]="1"
        self.assertEqual(self.call(token,"ozon_price_update",changed)["status"],"action_unavailable")
        self.assertFalse(self.writes)

    def test_price_batch_stops_at_deadline_and_reports_unattempted_items(self):
        self.prepare()
        key,_=self.app.external_keys.create("prices",secrets.token_urlsafe(16),self.now,"catalog_ozon_prices")
        store=market_actions.Store(self.app,subject="fixture-client")
        args={"items":[{"product_id":str(n),"price":"100","currency":"RUB"} for n in (101,102,103)],
              "request_id":secrets.token_urlsafe(16)}
        with patch("market_actions.time.monotonic",side_effect=[10,10,31,31]), \
             patch.object(store,"propose_checked",return_value={"status":"pending","proposal_id":"fixture"}) as propose:
            result=store.propose_price_batch(key,args)
        self.assertEqual([item["status"] for item in result["items"]],["pending","not_attempted","not_attempted"])
        self.assertEqual(result["items"][1]["reason"],"batch_time_budget_exhausted")
        self.assertEqual(propose.call_count,1)
        self.assertEqual(propose.call_args.kwargs["deadline"],30)
        self.assertFalse(self.writes)

    def test_generic_catalog_cannot_bypass_media_preview(self):
        self.prepare()
        _,generic=self.app.external_keys.create("old",secrets.token_urlsafe(16),self.now,"catalog_operations")
        request={"operation_id":"ozon_post_v2_product_pictures_import","input":{"body":{"items":[
                   {"offer_id":"300020","primary_image":FIRST,"images":[PRIMARY]}]}},
                 "request_id":secrets.token_urlsafe(16)}
        result=self.call(generic,"market_api_propose",request)
        self.assertEqual(result["status"],"action_unavailable")
        self.assertFalse(self.writes)


if __name__ == "__main__":
    unittest.main()
