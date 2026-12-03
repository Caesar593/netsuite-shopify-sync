import argparse
import sys
from datetime import datetime

from .config import ConfigError, load_config
from .netsuite import netsuite_client
from .shopify import shopify_client
from .state import StateError, load_state
from .sync import ITEM_ERRORS, Clients, Log, sync_fulfillments, sync_inventory, sync_orders


def iso8601(value: str) -> str:
    try:
        datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"not an ISO 8601 timestamp: {value}") from exc
    return value


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="nss", description="Shopify <-> NetSuite sync")
    parser.add_argument("command", choices=["orders", "inventory", "fulfillments", "all"])
    parser.add_argument("--dry-run", action="store_true", help="read both systems, write nothing")
    parser.add_argument(
        "--since",
        type=iso8601,
        help="fetch Shopify orders updated since this time, instead of the saved cursor",
    )
    return parser


def run(
    command: str,
    clients: Clients,
    state: dict,
    dry_run: bool,
    since: str | None = None,
    log: Log = print,
) -> int:
    """Run the requested steps in order. Returns the process exit code."""
    steps = {
        "orders": lambda: sync_orders(clients, state, dry_run, log, since=since),
        "fulfillments": lambda: sync_fulfillments(clients, state, dry_run, log),
        "inventory": lambda: sync_inventory(clients, dry_run, log),
    }
    names = list(steps) if command == "all" else [command]
    failed = 0
    for name in names:
        try:
            failed += steps[name]()["failed"]
        except ITEM_ERRORS as exc:
            # A failed read (after retries) stops this step but not the next one.
            log(f"FAILED step {name}: {exc}")
            failed += 1
    return 1 if failed else 0


def main(argv: list[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        config = load_config()
        state = load_state(config.sync_state_path)
    except (ConfigError, StateError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    clients = Clients(config, netsuite_client(config), shopify_client(config))
    return run(args.command, clients, state, args.dry_run, args.since)
