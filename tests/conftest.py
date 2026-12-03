"""Offline fakes for NetSuite and Shopify, built on httpx.MockTransport."""

import json
import re
from pathlib import Path

import httpx
import pytest

from netsuite_shopify_sync.config import load_config
from netsuite_shopify_sync.netsuite import netsuite_client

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
