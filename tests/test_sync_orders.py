import hashlib
from pathlib import Path

from conftest import fixed_clock

from netsuite_shopify_sync.state import load_state
from netsuite_shopify_sync.sync import customer_external_id, sync_orders


def run(clients, dry_run=False, since=None):
    lines = []
    state = load_state(clients.config.sync_state_path)
    counts = sync_orders(clients, state, dry_run, lines.append, since=since, now=fixed_clock())
    return counts, lines


def test_creates_salesorder_with_discounted_rates_and_shipping(clients, fake_netsuite):
    run(clients)
    so = fake_netsuite.salesorders["shopify-order-5550001"]
    assert so["entity"] == {"externalId": "shopify-customer-7770001"}
    assert so["otherRefNum"] == "#1001"
    assert so["tranDate"] == "2026-11-28"
    assert so["subsidiary"] == {"id": "1"}
    lines = [(li["item"]["id"], li["quantity"], li["rate"]) for li in so["item"]["items"]]
    # Mugs: (2 x 18.00 - 3.60 discount) / 2 = 16.20. Tote: 24.00 - 2.40 = 21.60.
    assert lines == [("501", 2, 16.2), ("502", 1, 21.6), ("900", 1, 6.95)]
    assert so["shippingAddress"]["addr1"] == "14 Wharf Street"
    assert so["shippingAddress"]["country"] == {"id": "US"}


def test_registered_customer_upserted_with_names(clients, fake_netsuite):
    run(clients)
    assert fake_netsuite.customers["shopify-customer-7770001"] == {
        "email": "maya.chen@example.com",
        "phone": "+15550100142",
        "isPerson": True,
        "firstName": "Maya",
        "lastName": "Chen",
        "subsidiary": {"id": "1"},
    }


def test_guest_customer_keyed_by_hash_of_lowercased_email(clients, fake_netsuite):
    run(clients)
    digest = hashlib.sha1(b"sam.ortiz@example.com").hexdigest()[:12]
    eid = f"shopify-guest-{digest}"
    assert eid in fake_netsuite.customers
    assert fake_netsuite.salesorders["shopify-order-5550002"]["entity"] == {"externalId": eid}


def test_customer_without_id_or_email_keyed_by_order():
    order = {"id": 5550099, "name": "#1099", "customer": None, "email": None}
    assert customer_external_id(order) == "shopify-order-customer-5550099"


def test_pending_and_cancelled_orders_are_skipped(clients, fake_netsuite):
    counts, lines = run(clients)
    assert "skip order shopify-order-5550003 (#1003): financial_status=pending" in lines
    assert "skip order shopify-order-5550004 (#1004): cancelled" in lines
    assert counts["skipped"] == 2
    assert "shopify-order-5550003" not in fake_netsuite.salesorders
    assert "shopify-order-5550004" not in fake_netsuite.salesorders


def test_unknown_sku_fails_that_order_only(clients, fake_netsuite):
    counts, lines = run(clients)
    assert counts["failed"] == 1
    assert counts["created"] == 2
    assert "FAILED order shopify-order-5550005 (#1005): unknown SKU HG-OLD-99" in lines
    assert "shopify-order-5550005" not in fake_netsuite.salesorders
    assert "shopify-customer-7770005" not in fake_netsuite.customers


def test_line_without_sku_fails_the_order(clients, fake_shopify, fake_netsuite):
    fake_shopify.order_pages[0][0]["line_items"][1]["sku"] = ""
    _, lines = run(clients)
    assert "FAILED order shopify-order-5550001 (#1001): line 'Canvas Tote' has no SKU" in lines
    assert "shopify-order-5550001" not in fake_netsuite.salesorders


def test_failure_holds_cursor_success_advances_it(clients, fake_shopify):
    run(clients, since="2026-11-28T00:00:00Z")
    state = load_state(clients.config.sync_state_path)
    assert set(state["orders"]) == {"5550001", "5550002"}
    assert state["cursors"] == {}

    del fake_shopify.order_pages[1][1]  # drop the order with the unknown SKU
    counts, _ = run(clients)
    assert counts["failed"] == 0
    state = load_state(clients.config.sync_state_path)
    assert state["cursors"]["orders_updated_at_min"] == "2026-12-01T06:00:00Z"


def test_rerun_posts_nothing(clients, fake_netsuite):
    run(clients)
    writes_after_first = len(fake_netsuite.writes)
    counts, _ = run(clients)
    assert len(fake_netsuite.writes) == writes_after_first
    assert counts["already_synced"] == 2


def test_rerun_without_state_file_checks_netsuite_external_id(clients, fake_netsuite):
    run(clients)
    Path(clients.config.sync_state_path).unlink()
    writes_after_first = len(fake_netsuite.writes)
    counts, lines = run(clients)
    assert len(fake_netsuite.writes) == writes_after_first
    assert "skip order shopify-order-5550001 (#1001): already in NetSuite" in lines
    assert set(load_state(clients.config.sync_state_path)["orders"]) == {"5550001", "5550002"}


def test_dry_run_writes_nothing(clients, fake_netsuite, fake_shopify):
    counts, lines = run(clients, dry_run=True)
    assert fake_netsuite.writes == []
    assert fake_shopify.writes == []
    assert not Path(clients.config.sync_state_path).exists()
    assert counts["created"] == 2
    assert (
        "DRY-RUN create salesorder shopify-order-5550001 (#1001) "
        "customer shopify-customer-7770001 lines=2 total=60.95"
    ) in lines
