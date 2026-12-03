"""Offline fakes for NetSuite and Shopify, built on httpx.MockTransport."""

import json
import re
from datetime import datetime
from pathlib import Path

import httpx
import pytest

from netsuite_shopify_sync.config import load_config
from netsuite_shopify_sync.netsuite import netsuite_client
from netsuite_shopify_sync.shopify import shopify_client
from netsuite_shopify_sync.sync import Clients

FIXTURES = Path(__file__).parent / "fixtures"

ENV = {
    "NETSUITE_ACCOUNT_ID": "1234567_SB1",
    "NETSUITE_CONSUMER_KEY": "test-consumer-key",
    "NETSUITE_CONSUMER_SECRET": "test-consumer-secret",
    "NETSUITE_TOKEN_ID": "test-token-id",
    "NETSUITE_TOKEN_SECRET": "test-token-secret",
    "NETSUITE_SUBSIDIARY_ID": "1",
    "NETSUITE_LOCATION_ID": "3",
    "NETSUITE_SHIPPING_ITEM_ID": "900",
    "SHOPIFY_SHOP_DOMAIN": "harbor-goods.myshopify.com",
    "SHOPIFY_ACCESS_TOKEN": "shpat_test",
    "SHOPIFY_LOCATION_ID": "61000001",
}


def load(name: str):
    return json.loads((FIXTURES / name).read_text())


def no_sleep(seconds: float) -> None:
    pass


class FakeNetSuite:
    """Answers SuiteQL from fixtures and remembers records written to it."""

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.customers: dict[str, dict] = {}
        self.salesorders: dict[str, dict] = {}
        self.queued: list[httpx.Response] = []

    @property
    def writes(self) -> list[httpx.Request]:
        return [
            r
            for r in self.requests
            if r.method in ("POST", "PUT") and not r.url.path.endswith("/suiteql")
        ]

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if self.queued:
            return self.queued.pop(0)
        path = request.url.path.removeprefix("/services/rest/")
        if path == "query/v1/suiteql":
            return self.suiteql(request)
        if request.method == "PUT" and path.startswith("record/v1/customer/eid:"):
            self.customers[path.split("eid:")[1]] = json.loads(request.content)
            return httpx.Response(204)
        if request.method == "GET" and path.startswith("record/v1/salesorder/eid:"):
            eid = path.split("eid:")[1]
            if eid in self.salesorders:
                return httpx.Response(200, json={"externalId": eid})
            return httpx.Response(404, json=load("netsuite_404.json"))
        if request.method == "POST" and path == "record/v1/salesorder":
            body = json.loads(request.content)
            self.salesorders[body["externalId"]] = body
            new_id = 9000 + len(self.salesorders)
            location = f"{request.url.scheme}://{request.url.host}/services/rest/{path}/{new_id}"
            return httpx.Response(204, headers={"Location": location})
        raise AssertionError(f"unexpected NetSuite request {request.method} {path}")

    def suiteql(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["Prefer"] == "transient"
        query = json.loads(request.content)["q"]
        offset = int(request.url.params["offset"])
        if "FROM item WHERE itemid" in query:
            sku = re.search(r"itemid = '(.*)'$", query).group(1).replace("''", "'")
            page = load("netsuite_items.json")
            page["items"] = [i for i in page["items"] if i["itemid"] == sku]
            page["count"] = page["totalResults"] = len(page["items"])
            return httpx.Response(200, json=page)
        if "inventoryBalance" in query:
            name = (
                "netsuite_inventory_page1.json" if offset == 0 else "netsuite_inventory_page2.json"
            )
            return httpx.Response(200, json=load(name))
        if "ItemShip" in query:
            return httpx.Response(200, json=load("netsuite_fulfillments.json"))
        if "trackingnumbermap" in query:
            return httpx.Response(200, json=load("netsuite_tracking.json"))
        raise AssertionError(f"unexpected SuiteQL: {query}")


class FakeShopify:
    """Serves orders, products, inventory and fulfillment orders from fixtures."""

    base = "https://harbor-goods.myshopify.com/admin/api/2025-10"

    def __init__(self):
        self.requests: list[httpx.Request] = []
        self.order_pages = [
            load("shopify_orders_page1.json")["orders"],
            load("shopify_orders_page2.json")["orders"],
        ]
        self.product_pages = [
            load("shopify_products_page1.json")["products"],
            load("shopify_products_page2.json")["products"],
        ]
        self.levels = {
            level["inventory_item_id"]: level
            for level in load("shopify_inventory_levels.json")["inventory_levels"]
        }
        self.fulfillment_orders = {
            order_id: load(f"shopify_fulfillment_orders_{order_id}.json")["fulfillment_orders"]
            for order_id in ("5550001", "5550002")
        }
        self.fulfillments: list[dict] = []
        self.queued: list[httpx.Response] = []

    @property
    def writes(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.method in ("POST", "PUT")]

    def paged(self, request: httpx.Request, name: str, pages: list[list], **filters):
        params = dict(request.url.params)
        if "page_info" in params:
            # Shopify rejects repeated filters when page_info is present.
            assert set(params) == {"limit", "page_info"}, params
            return httpx.Response(200, json={name: pages[1]})
        for key, value in filters.items():
            assert params.get(key) == value, (key, params)
        link = f'<{self.base}/{name}.json?limit=250&page_info=eyJsYXN0X2lkIjo>; rel="next"'
        return httpx.Response(200, json={name: pages[0]}, headers={"Link": link})

    def handler(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        assert request.headers["X-Shopify-Access-Token"] == "shpat_test"
        if self.queued:
            return self.queued.pop(0)
        path = request.url.path.removeprefix("/admin/api/2025-10/")
        method = request.method
        if method == "GET" and path == "orders.json":
            return self.paged(
                request, "orders", self.order_pages, status="any", financial_status="paid"
            )
        if method == "GET" and path == "products.json":
            return self.paged(request, "products", self.product_pages, fields="id,variants")
        if method == "GET" and (match := re.fullmatch(r"orders/(\d+)\.json", path)):
            orders = [o for page in self.order_pages for o in page]
            order = next(o for o in orders if str(o["id"]) == match.group(1))
            return httpx.Response(200, json={"order": order})
        if method == "GET" and (
            match := re.fullmatch(r"orders/(\d+)/fulfillment_orders\.json", path)
        ):
            return httpx.Response(
                200, json={"fulfillment_orders": self.fulfillment_orders[match.group(1)]}
            )
        if method == "GET" and path == "inventory_levels.json":
            assert request.url.params["location_ids"] == "61000001"
            ids = [int(i) for i in request.url.params["inventory_item_ids"].split(",")]
            levels = [self.levels[i] for i in ids if i in self.levels]
            return httpx.Response(200, json={"inventory_levels": levels})
        if method == "POST" and path == "inventory_levels/set.json":
            body = json.loads(request.content)
            if body["inventory_item_id"] not in self.levels:
                errors = {"errors": ["Inventory item is not stocked at the location"]}
                return httpx.Response(422, json=errors)
            self.levels[body["inventory_item_id"]]["available"] = body["available"]
            return httpx.Response(200, json={"inventory_level": body})
        if method == "POST" and path == "fulfillments.json":
            return self.create_fulfillment(json.loads(request.content)["fulfillment"])
        raise AssertionError(f"unexpected Shopify request {method} {path}")

    def create_fulfillment(self, fulfillment: dict) -> httpx.Response:
        self.fulfillments.append(fulfillment)
        all_orders = [fo for fos in self.fulfillment_orders.values() for fo in fos]
        for group in fulfillment["line_items_by_fulfillment_order"]:
            fo = next(f for f in all_orders if f["id"] == group["fulfillment_order_id"])
            for item in group["fulfillment_order_line_items"]:
                line = next(li for li in fo["line_items"] if li["id"] == item["id"])
                line["fulfillable_quantity"] -= item["quantity"]
            if all(li["fulfillable_quantity"] == 0 for li in fo["line_items"]):
                fo["status"] = "closed"
        new_id = 4440000 + len(self.fulfillments)
        return httpx.Response(201, json={"fulfillment": {"id": new_id, "status": "success"}})


@pytest.fixture
def config(tmp_path):
    return load_config({**ENV, "SYNC_STATE_PATH": str(tmp_path / "state.json")})


@pytest.fixture
def fake_netsuite():
    return FakeNetSuite()


@pytest.fixture
def ns(config, fake_netsuite):
    return netsuite_client(
        config, transport=httpx.MockTransport(fake_netsuite.handler), sleep=no_sleep
    )


@pytest.fixture
def fake_shopify():
    return FakeShopify()


@pytest.fixture
def shop(config, fake_shopify):
    return shopify_client(
        config, transport=httpx.MockTransport(fake_shopify.handler), sleep=no_sleep
    )


@pytest.fixture
def clients(config, ns, shop):
    return Clients(config=config, netsuite=ns, shopify=shop)


def fixed_clock(moment: str = "2026-12-01T06:00:00+00:00"):
    return lambda: datetime.fromisoformat(moment)
