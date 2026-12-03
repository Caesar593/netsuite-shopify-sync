import json

import pytest

from netsuite_shopify_sync.config import REQUIRED, ConfigError, load_config
from netsuite_shopify_sync.state import StateError, load_state, save_state

ENV = {
    "NETSUITE_ACCOUNT_ID": "1234567_SB1",
    "NETSUITE_CONSUMER_KEY": "ck",
    "NETSUITE_CONSUMER_SECRET": "cs",
    "NETSUITE_TOKEN_ID": "tk",
    "NETSUITE_TOKEN_SECRET": "ts",
    "NETSUITE_SHIPPING_ITEM_ID": "900",
    "SHOPIFY_SHOP_DOMAIN": "harbor-goods.myshopify.com",
    "SHOPIFY_ACCESS_TOKEN": "shpat_test",
    "SHOPIFY_LOCATION_ID": "61000001",
}


def test_config_lists_every_missing_var():
    with pytest.raises(ConfigError) as exc:
        load_config({"NETSUITE_ACCOUNT_ID": "1234567", "SHOPIFY_ACCESS_TOKEN": "  "})
    message = str(exc.value)
    for name in REQUIRED:
        if name != "NETSUITE_ACCOUNT_ID":
            assert name in message
    assert "NETSUITE_ACCOUNT_ID" not in message


def test_config_derives_sandbox_realm_and_host():
    config = load_config(ENV)
    assert config.netsuite_realm == "1234567_SB1"
    assert (
        config.netsuite_base_url == "https://1234567-sb1.suitetalk.api.netsuite.com/services/rest"
    )
    assert config.shopify_base_url == "https://harbor-goods.myshopify.com/admin/api/2025-10"
    assert config.netsuite_location_id is None
    assert config.sync_state_path == "./state.json"


def test_config_rejects_non_numeric_ids():
    with pytest.raises(ConfigError, match="NETSUITE_LOCATION_ID"):
        load_config({**ENV, "NETSUITE_LOCATION_ID": "1 OR 1=1"})


def test_state_missing_file_is_empty(tmp_path):
    assert load_state(tmp_path / "state.json") == {"orders": {}, "fulfillments": {}, "cursors": {}}


def test_state_round_trip_leaves_no_tmp_file(tmp_path):
    path = tmp_path / "state.json"
    state = load_state(path)
    state["orders"]["1"] = {"netsuite_externalId": "shopify-order-1"}
    save_state(path, state)
    assert load_state(path)["orders"]["1"]["netsuite_externalId"] == "shopify-order-1"
    assert [p.name for p in tmp_path.iterdir()] == ["state.json"]


def test_state_corrupt_file_fails_loudly(tmp_path):
    path = tmp_path / "state.json"
    path.write_text("{not json")
    with pytest.raises(StateError):
        load_state(path)
    path.write_text(json.dumps([1, 2]))
    with pytest.raises(StateError):
        load_state(path)
