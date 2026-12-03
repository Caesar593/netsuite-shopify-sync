import base64
import hashlib
import hmac
import json
from urllib.parse import unquote

import httpx

from netsuite_shopify_sync.netsuite import NetSuiteAuth

BASE = "https://1234567-sb1.suitetalk.api.netsuite.com/services/rest"


def fixed_auth():
    return NetSuiteAuth(
        realm="1234567_SB1",
        consumer_key="ck",
        consumer_secret="cs&1",
        token_id="tk",
        token_secret="ts",
        nonce=lambda: "nonce123",
        clock=lambda: 1700000000,
    )


def expected_signature(base_string: str) -> str:
    # Signing key is encoded consumer secret "&" encoded token secret; "&" -> %26.
    digest = hmac.new(b"cs%261&ts", base_string.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


def signature_from_header(header: str) -> str:
    fields = dict(part.split("=", 1) for part in header.removeprefix("OAuth ").split(", "))
    return unquote(fields["oauth_signature"].strip('"'))


def test_signature_includes_sorted_query_params():
    header = fixed_auth().header("POST", f"{BASE}/query/v1/suiteql?offset=10&limit=5")
    base_string = (
        "POST&https%3A%2F%2F1234567-sb1.suitetalk.api.netsuite.com%2Fservices%2Frest"
        "%2Fquery%2Fv1%2Fsuiteql&limit%3D5%26oauth_consumer_key%3Dck%26oauth_nonce%3Dnonce123"
        "%26oauth_signature_method%3DHMAC-SHA256%26oauth_timestamp%3D1700000000"
        "%26oauth_token%3Dtk%26oauth_version%3D1.0%26offset%3D10"
    )
    assert signature_from_header(header) == expected_signature(base_string)


def test_signature_without_query_and_with_colon_in_path():
    header = fixed_auth().header("PUT", f"{BASE}/record/v1/customer/eid:shopify-customer-1")
    base_string = (
        "PUT&https%3A%2F%2F1234567-sb1.suitetalk.api.netsuite.com%2Fservices%2Frest"
        "%2Frecord%2Fv1%2Fcustomer%2Feid%3Ashopify-customer-1"
        "&oauth_consumer_key%3Dck%26oauth_nonce%3Dnonce123"
        "%26oauth_signature_method%3DHMAC-SHA256%26oauth_timestamp%3D1700000000"
        "%26oauth_token%3Dtk%26oauth_version%3D1.0"
    )
    assert signature_from_header(header) == expected_signature(base_string)


def test_header_carries_uppercase_realm_and_oauth_fields():
    header = fixed_auth().header("GET", f"{BASE}/record/v1/salesorder/eid:x")
    assert header.startswith('OAuth realm="1234567_SB1", oauth_consumer_key="ck", oauth_token="tk"')
    assert 'oauth_signature_method="HMAC-SHA256"' in header
    assert 'oauth_timestamp="1700000000"' in header
    assert 'oauth_nonce="nonce123"' in header
    assert 'oauth_version="1.0"' in header


def test_each_retry_is_signed_again(ns, fake_netsuite):
    fake_netsuite.queued = [httpx.Response(429, json={"o:errorDetails": []})]
    assert ns.item_id_for_sku("HG-MUG-01") == "501"
    first, second = fake_netsuite.requests
    assert first.headers["Authorization"] != second.headers["Authorization"]


def test_suiteql_follows_has_more(ns, fake_netsuite):
    assert ns.inventory_by_sku("3") == {
        "HG-MUG-01": 42,
        "HG-TOTE-02": 15,
        "HG-CANDLE-03": 0,
        "HG-WHOLESALE-KIT": 8,
    }
    offsets = [r.url.params["offset"] for r in fake_netsuite.requests]
    assert offsets == ["0", "1000"]
    assert "ib.location = 3" in json.loads(fake_netsuite.requests[0].content)["q"]


def test_item_lookup_escapes_quotes_and_caches(ns, fake_netsuite):
    assert ns.item_id_for_sku("O'BRIEN-MUG") is None
    assert ns.item_id_for_sku("O'BRIEN-MUG") is None
    assert len(fake_netsuite.requests) == 1
    query = json.loads(fake_netsuite.requests[0].content)["q"]
    assert query.endswith("itemid = 'O''BRIEN-MUG'")


def test_salesorder_exists_treats_404_as_absent(ns, fake_netsuite):
    assert ns.salesorder_exists("shopify-order-1") is False
    fake_netsuite.salesorders["shopify-order-1"] = {}
    assert ns.salesorder_exists("shopify-order-1") is True


def test_fulfillments_grouped_with_tracking_and_carrier(ns, fake_netsuite):
    first, second = ns.fulfillments_since("2026-11-30", "900")
    query = json.loads(fake_netsuite.requests[0].content)["q"]
    assert "tl.item <> 900" in query
    assert first.ns_fulfillment_id == "8801"
    assert first.shopify_order_id == "5550001"
    assert first.tracking_number == "1Z999AA10123456784"
    assert first.carrier == "UPS"
    assert first.lines == [("HG-MUG-01", 2), ("HG-TOTE-02", 1)]
    assert second.carrier == "USPS"
