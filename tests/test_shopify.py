import httpx
from conftest import load

from netsuite_shopify_sync.shopify import shopify_client


def test_orders_follow_link_header_without_repeating_filters(shop, fake_shopify):
    orders = shop.list_paid_orders("2026-11-28T00:00:00Z")
    assert [o["name"] for o in orders] == ["#1001", "#1002", "#1003", "#1004", "#1005"]
    first, second = fake_shopify.requests
    assert first.url.params["updated_at_min"] == "2026-11-28T00:00:00Z"
    assert set(second.url.params) == {"limit", "page_info"}


def test_inventory_item_map_paginates_and_skips_blank_skus(shop):
    assert shop.inventory_item_ids_by_sku() == {
        "HG-MUG-01": 4300001,
        "HG-TOTE-02": 4300002,
        "HG-CANDLE-03": 4300003,
    }


def test_inventory_levels_requested_in_chunks_of_50(shop, fake_shopify):
    ids = list(range(4300001, 4300121))
    levels = shop.available_by_inventory_item(ids)
    assert levels == {4300001: 40, 4300002: 15, 4300003: 0}
    chunk_sizes = [
        len(r.url.params["inventory_item_ids"].split(",")) for r in fake_shopify.requests
    ]
    assert chunk_sizes == [50, 50, 20]


def test_shopify_429_waits_for_retry_after(config, fake_shopify):
    sleeps = []
    shop = shopify_client(
        config, transport=httpx.MockTransport(fake_shopify.handler), sleep=sleeps.append
    )
    fake_shopify.queued = [
        httpx.Response(429, json=load("shopify_429.json"), headers={"Retry-After": "2.0"})
    ]
    shop.fulfillment_orders("5550001")
    assert sleeps == [2.0]
