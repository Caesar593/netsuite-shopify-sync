import json
from pathlib import Path

from conftest import fixed_clock

from netsuite_shopify_sync.state import load_state
from netsuite_shopify_sync.sync import sync_fulfillments, sync_inventory


def run_inventory(clients, dry_run=False):
    lines = []
    return sync_inventory(clients, dry_run, lines.append), lines


def run_fulfillments(clients, dry_run=False):
    lines = []
    state = load_state(clients.config.sync_state_path)
    counts = sync_fulfillments(clients, state, dry_run, lines.append, now=fixed_clock())
    return counts, lines


def test_inventory_sets_only_quantities_that_differ(clients, fake_shopify):
    counts, lines = run_inventory(clients)
    sets = [json.loads(r.content) for r in fake_shopify.writes]
    assert sets == [{"location_id": 61000001, "inventory_item_id": 4300001, "available": 42}]
    assert "set inventory HG-MUG-01 40 -> 42" in lines
    assert "skip inventory HG-WHOLESALE-KIT: not in Shopify" in lines
    assert counts == {"updated": 1, "unchanged": 2, "unmatched": 1}


def test_inventory_failure_on_one_sku_does_not_stop_others(clients, fake_shopify):
    del fake_shopify.levels[4300002]  # tote not stocked at the location: Shopify returns 422
    counts, lines = run_inventory(clients)
    assert counts["failed"] == 1
    assert counts["updated"] == 1
    assert any(line.startswith("FAILED inventory HG-TOTE-02: POST") for line in lines)


def test_inventory_dry_run_writes_nothing(clients, fake_shopify):
    counts, lines = run_inventory(clients, dry_run=True)
    assert fake_shopify.writes == []
    assert "DRY-RUN set inventory HG-MUG-01 40 -> 42" in lines


def test_fulfillment_posted_with_tracking(clients, fake_shopify):
    counts, lines = run_fulfillments(clients)
    assert fake_shopify.fulfillments == [
        {
            "line_items_by_fulfillment_order": [
                {
                    "fulfillment_order_id": 6600001,
                    "fulfillment_order_line_items": [
                        {"id": 7700001, "quantity": 2},
                        {"id": 7700002, "quantity": 1},
                    ],
                }
            ],
            "notify_customer": True,
            "tracking_info": {"number": "1Z999AA10123456784", "company": "UPS"},
        }
    ]
    state = load_state(clients.config.sync_state_path)
    assert state["fulfillments"]["8801"]["shopify_fulfillment_id"] == "4440001"


def test_already_fulfilled_in_shopify_is_marked_done_without_posting(clients, fake_shopify):
    counts, lines = run_fulfillments(clients)
    assert "skip fulfillment 8802 for order 5550002: already fulfilled in Shopify" in lines
    assert counts["already_fulfilled"] == 1
    assert len(fake_shopify.fulfillments) == 1
    state = load_state(clients.config.sync_state_path)
    assert state["fulfillments"]["8802"]["shopify_fulfillment_id"] == "already-fulfilled"


def test_fulfillment_rerun_posts_nothing_and_uses_date_cursor(clients, fake_shopify, fake_netsuite):
    run_fulfillments(clients)
    counts, _ = run_fulfillments(clients)
    assert len(fake_shopify.fulfillments) == 1
    assert counts["already_synced"] == 2
    state = load_state(clients.config.sync_state_path)
    assert state["cursors"]["fulfillments_modified_since"] == "2026-11-30"
    queries = [json.loads(r.content)["q"] for r in fake_netsuite.requests]
    assert "TO_DATE('2026-11-30', 'YYYY-MM-DD')" in [q for q in queries if "ItemShip" in q][-1]


def test_fulfillment_with_sku_not_on_order_fails_alone(clients, fake_shopify):
    fake_shopify.order_pages[0][0]["line_items"][1]["sku"] = "HG-TOTE-RED"
    counts, lines = run_fulfillments(clients)
    assert "FAILED fulfillment 8801: SKU HG-TOTE-02 is not on Shopify order 5550001" in lines
    assert counts["already_fulfilled"] == 1
    assert load_state(clients.config.sync_state_path)["cursors"] == {}


def test_fulfillment_dry_run_writes_nothing(clients, fake_shopify):
    counts, lines = run_fulfillments(clients, dry_run=True)
    assert fake_shopify.writes == []
    assert not Path(clients.config.sync_state_path).exists()
    assert counts["created"] == 1
