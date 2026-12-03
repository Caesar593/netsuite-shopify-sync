"""Run `nss all --dry-run` against the test fixtures and print the output.

The README's worked example is this script's output: python tests/dry_run_example.py
"""

import tempfile

import httpx
from conftest import ENV, FakeNetSuite, FakeShopify, no_sleep

from netsuite_shopify_sync.cli import run
from netsuite_shopify_sync.config import load_config
from netsuite_shopify_sync.netsuite import netsuite_client
from netsuite_shopify_sync.shopify import shopify_client
from netsuite_shopify_sync.state import load_state
from netsuite_shopify_sync.sync import Clients


def dry_run_lines() -> list[str]:
    lines: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        config = load_config({**ENV, "SYNC_STATE_PATH": f"{tmp}/state.json"})
        ns = netsuite_client(config, httpx.MockTransport(FakeNetSuite().handler), no_sleep)
        shop = shopify_client(config, httpx.MockTransport(FakeShopify().handler), no_sleep)
        state = load_state(config.sync_state_path)
        run("all", Clients(config, ns, shop), state, dry_run=True, log=lines.append)
    return lines


if __name__ == "__main__":
    print("\n".join(dry_run_lines()))
