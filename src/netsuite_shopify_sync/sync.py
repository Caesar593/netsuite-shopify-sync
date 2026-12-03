"""The sync steps. Each one reads both sides, decides, and writes only when not a dry run."""

import hashlib
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

import httpx

from .config import Config
from .http import ApiError
from .netsuite import NetSuiteClient
from .shopify import ShopifyClient
from .state import save_state

Log = Callable[[str], None]
Clock = Callable[[], datetime]

# Per-item errors we report and move past. Anything else is a bug and stops the run.
ITEM_ERRORS = (ApiError, httpx.HTTPError)


class SyncError(Exception):
    pass


@dataclass
class Clients:
    config: Config
    netsuite: NetSuiteClient
    shopify: ShopifyClient


def utc_now() -> datetime:
    return datetime.now(UTC)


def iso(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def money(value) -> Decimal:
    return Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def record(clients: Clients, state: dict, section: str, key: str, value: dict) -> None:
    state[section][key] = value
    save_state(clients.config.sync_state_path, state)


def summary(step: str, counts: Counter, keys: tuple[str, ...], dry_run: bool) -> str:
    parts = " ".join(f"{key}={counts[key]}" for key in keys)
    return f"{'DRY-RUN ' if dry_run else ''}summary {step}: {parts}"


# --- orders ---------------------------------------------------------------


def skip_reason(order: dict) -> str | None:
    if order.get("cancelled_at"):
        return "cancelled"
    if order.get("financial_status") != "paid":
        return f"financial_status={order.get('financial_status')}"
    return None


def customer_external_id(order: dict) -> str:
    customer = order.get("customer") or {}
    if customer.get("id"):
        return f"shopify-customer-{customer['id']}"
    email = order.get("email") or customer.get("email")
    if email:
        digest = hashlib.sha1(email.strip().lower().encode()).hexdigest()[:12]
        return f"shopify-guest-{digest}"
    return f"shopify-order-customer-{order['id']}"


def customer_body(order: dict, config: Config) -> dict:
    customer = order.get("customer") or {}
    address = order.get("billing_address") or order.get("shipping_address") or {}
    first = customer.get("first_name") or address.get("first_name")
    last = customer.get("last_name") or address.get("last_name")
    body = {
        "email": order.get("email") or customer.get("email"),
        "phone": customer.get("phone"),
    }
    if first and last:
        body.update(isPerson=True, firstName=first, lastName=last)
    else:
        body.update(isPerson=False, companyName=body["email"] or f"Shopify order {order['name']}")
    if config.netsuite_subsidiary_id:
        body["subsidiary"] = {"id": config.netsuite_subsidiary_id}
    return {k: v for k, v in body.items() if v is not None}


def line_rate(line: dict) -> Decimal:
    discounts = sum(money(d["amount"]) for d in line.get("discount_allocations", []))
    total = money(line["price"]) * line["quantity"] - discounts
    return money(total / line["quantity"])


def shipping_total(order: dict) -> Decimal:
    total = Decimal("0.00")
    for line in order.get("shipping_lines", []):
        total += money(line["price"])
        total -= sum(money(d["amount"]) for d in line.get("discount_allocations", []))
    return total


def shipping_address(order: dict) -> dict | None:
    address = order.get("shipping_address")
    if not address:
        return None
    fields = {
        "addressee": " ".join(
            p for p in (address.get("first_name"), address.get("last_name")) if p
        ),
        "addr1": address.get("address1"),
        "addr2": address.get("address2"),
        "city": address.get("city"),
        "state": address.get("province_code"),
        "zip": address.get("zip"),
        "country": {"id": address["country_code"]} if address.get("country_code") else None,
    }
    return {k: v for k, v in fields.items() if v}


def salesorder_body(order: dict, customer_eid: str, clients: Clients) -> tuple[dict, Decimal]:
    """Build the sales order body. Raises SyncError if any line can't be mapped."""
    config = clients.config
    location = {"id": config.netsuite_location_id} if config.netsuite_location_id else None
    lines, problems, total = [], [], Decimal("0.00")
    for line in order["line_items"]:
        sku = line.get("sku")
        if not sku:
            problems.append(f"line '{line.get('name')}' has no SKU")
            continue
        item_id = clients.netsuite.item_id_for_sku(sku)
        if item_id is None:
            problems.append(f"unknown SKU {sku}")
            continue
        rate = line_rate(line)
        total += rate * line["quantity"]
        # price -1 is the "Custom" price level; without it NetSuite may replace
        # our rate with the item's base price.
        so_line = {
            "item": {"id": item_id},
            "quantity": line["quantity"],
            "price": {"id": "-1"},
            "rate": float(rate),
        }
        if location:
            so_line["location"] = location
        lines.append(so_line)
    if problems:
        raise SyncError("; ".join(problems))

    shipping = shipping_total(order)
    if shipping:
        total += shipping
        lines.append(
            {
                "item": {"id": config.netsuite_shipping_item_id},
                "quantity": 1,
                "price": {"id": "-1"},
                "rate": float(shipping),
            }
        )

    body = {
        "externalId": f"shopify-order-{order['id']}",
        # Reference by external id; NetSuite resolves it to the customer we just upserted.
        "entity": {"externalId": customer_eid},
        "tranDate": order["created_at"][:10],
        "otherRefNum": order["name"],
        "memo": f"Shopify order {order['name']} (netsuite-shopify-sync)",
        "item": {"items": lines},
    }
    if config.netsuite_subsidiary_id:
        body["subsidiary"] = {"id": config.netsuite_subsidiary_id}
    if location:
        body["location"] = location
    if address := shipping_address(order):
        body["shippingAddress"] = address
    return body, total


def sync_order(order: dict, clients: Clients, state: dict, dry_run: bool, log: Log, now: Clock):
    """Sync one order. Returns the counter key for what happened."""
    order_id, name = str(order["id"]), order["name"]
    so_eid = f"shopify-order-{order_id}"

    if reason := skip_reason(order):
        log(f"skip order {so_eid} ({name}): {reason}")
        return "skipped"
    if order_id in state["orders"]:
        return "already_synced"
    if clients.netsuite.salesorder_exists(so_eid):
        log(f"skip order {so_eid} ({name}): already in NetSuite")
        if not dry_run:
            record(
                clients,
                state,
                "orders",
                order_id,
                {"netsuite_externalId": so_eid, "synced_at": iso(now())},
            )
        return "already_synced"

    customer_eid = customer_external_id(order)
    body, total = salesorder_body(order, customer_eid, clients)
    item_lines = len(order["line_items"])
    action = (
        f"salesorder {so_eid} ({name}) customer {customer_eid} lines={item_lines} total={total}"
    )
    if dry_run:
        log(f"DRY-RUN upsert customer {customer_eid}")
        log(f"DRY-RUN create {action}")
        return "created"

    clients.netsuite.upsert_customer(customer_eid, customer_body(order, clients.config))
    log(f"upsert customer {customer_eid}")
    internal_id = clients.netsuite.create_salesorder(body)
    record(
        clients, state, "orders", order_id, {"netsuite_externalId": so_eid, "synced_at": iso(now())}
    )
    log(f"create {action} id={internal_id}")
    return "created"


def sync_orders(
    clients: Clients,
    state: dict,
    dry_run: bool,
    log: Log = print,
    since: str | None = None,
    now: Clock = utc_now,
) -> Counter:
    started = now()
    cursor = since or state["cursors"].get("orders_updated_at_min")
    counts: Counter = Counter()
    for order in clients.shopify.list_paid_orders(cursor):
        try:
            counts[sync_order(order, clients, state, dry_run, log, now)] += 1
        except (SyncError, *ITEM_ERRORS) as exc:
            log(f"FAILED order shopify-order-{order['id']} ({order['name']}): {exc}")
            counts["failed"] += 1

    if not dry_run and not counts["failed"]:
        state["cursors"]["orders_updated_at_min"] = iso(started)
        save_state(clients.config.sync_state_path, state)
    log(summary("orders", counts, ("created", "already_synced", "skipped", "failed"), dry_run))
    return counts
