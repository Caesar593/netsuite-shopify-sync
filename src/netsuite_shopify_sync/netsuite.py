"""NetSuite REST record API and SuiteQL client, with OAuth 1.0a token-based auth."""

import base64
import hashlib
import hmac
import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, quote, urlsplit

import httpx

from .config import Config
from .http import ApiError, request_with_retry

SUITEQL_PAGE_SIZE = 1000  # NetSuite's maximum


def percent_encode(value: str) -> str:
    return quote(value, safe="~")


def oauth_signature(
    method: str, url: str, oauth_params: dict[str, str], consumer_secret: str, token_secret: str
) -> str:
    """HMAC-SHA256 signature per RFC 5849 section 3.4."""
    parts = urlsplit(url)
    base_url = f"{parts.scheme.lower()}://{parts.netloc.lower()}{parts.path}"
    params = parse_qsl(parts.query, keep_blank_values=True) + list(oauth_params.items())
    normalized = "&".join(
        f"{k}={v}" for k, v in sorted((percent_encode(k), percent_encode(v)) for k, v in params)
    )
    base_string = "&".join([method.upper(), percent_encode(base_url), percent_encode(normalized)])
    key = f"{percent_encode(consumer_secret)}&{percent_encode(token_secret)}"
    digest = hmac.new(key.encode(), base_string.encode(), hashlib.sha256).digest()
    return base64.b64encode(digest).decode()


class NetSuiteAuth(httpx.Auth):
    """Signs every request, including each retry, with a fresh nonce and timestamp."""

    def __init__(
        self,
        realm: str,
        consumer_key: str,
        consumer_secret: str,
        token_id: str,
        token_secret: str,
        nonce: Callable[[], str] = lambda: secrets.token_hex(16),
        clock: Callable[[], float] = time.time,
    ):
        self.realm = realm
        self.consumer_key = consumer_key
        self.consumer_secret = consumer_secret
        self.token_id = token_id
        self.token_secret = token_secret
        self.nonce = nonce
        self.clock = clock

    def header(self, method: str, url: str) -> str:
        params = {
            "oauth_consumer_key": self.consumer_key,
            "oauth_token": self.token_id,
            "oauth_signature_method": "HMAC-SHA256",
            "oauth_timestamp": str(int(self.clock())),
            "oauth_nonce": self.nonce(),
            "oauth_version": "1.0",
        }
        params["oauth_signature"] = oauth_signature(
            method, url, params, self.consumer_secret, self.token_secret
        )
        fields = [f'realm="{self.realm}"'] + [
            f'{k}="{percent_encode(v)}"' for k, v in params.items()
        ]
        return "OAuth " + ", ".join(fields)

    def auth_flow(self, request):
        request.headers["Authorization"] = self.header(request.method, str(request.url))
        yield request


@dataclass
class Fulfillment:
    ns_fulfillment_id: str
    shopify_order_id: str
    tracking_number: str | None
    carrier: str | None
    lines: list[tuple[str, int]] = field(default_factory=list)


def sql_string(value: str) -> str:
    return "'" + value.replace("'", "''") + "'"


def carrier_from_ship_method(ship_method: str | None) -> str | None:
    """Best-effort mapping of a NetSuite ship method name to a Shopify carrier name."""
    if not ship_method:
        return None
    upper = ship_method.upper()
    for needle, company in (("USPS", "USPS"), ("UPS", "UPS"), ("FEDEX", "FedEx"), ("DHL", "DHL")):
        if needle in upper:
            return company
    return ship_method


class NetSuiteClient:
    def __init__(self, base_url: str, http: httpx.Client, sleep=time.sleep):
        self.base_url = base_url
        self.http = http
        self.sleep = sleep
        self._item_ids: dict[str, str | None] = {}

    def _request(self, method: str, path: str, **kwargs) -> httpx.Response:
        url = f"{self.base_url}/{path}"
        return request_with_retry(self.http, method, url, sleep=self.sleep, **kwargs)

    def suiteql(self, query: str) -> list[dict]:
        rows: list[dict] = []
        offset = 0
        while True:
            response = self._request(
                "POST",
                "query/v1/suiteql",
                params={"limit": SUITEQL_PAGE_SIZE, "offset": offset},
                headers={"Prefer": "transient"},
                json={"q": query},
            )
            page = response.json()
            rows.extend(page.get("items", []))
            if not page.get("hasMore"):
                return rows
            offset += SUITEQL_PAGE_SIZE

    def upsert_customer(self, external_id: str, body: dict) -> None:
        # PUT on an eid: path is NetSuite's upsert: create if absent, update if present.
        self._request("PUT", f"record/v1/customer/eid:{external_id}", json=body)

    def salesorder_exists(self, external_id: str) -> bool:
        try:
            self._request("GET", f"record/v1/salesorder/eid:{external_id}")
        except ApiError as exc:
            if exc.status == 404:
                return False
            raise
        return True

    def create_salesorder(self, body: dict) -> str | None:
        """Create a sales order. Returns the new internal id from the Location header."""
        response = self._request("POST", "record/v1/salesorder", json=body)
        location = response.headers.get("Location")
        return location.rstrip("/").rsplit("/", 1)[-1] if location else None

    def item_id_for_sku(self, sku: str) -> str | None:
        if sku not in self._item_ids:
            rows = self.suiteql(f"SELECT id FROM item WHERE itemid = {sql_string(sku)}")
            self._item_ids[sku] = str(rows[0]["id"]) if rows else None
        return self._item_ids[sku]

    def inventory_by_sku(self, location_id: str | None) -> dict[str, int]:
        # Written against the inventoryBalance table, which needs Multi-Location
        # Inventory. Accounts without MLI may need item.quantityavailable instead.
        # Verify in a sandbox before relying on the numbers.
        where = f"WHERE ib.location = {int(location_id)}" if location_id else ""
        rows = self.suiteql(
            "SELECT item.itemid AS sku, SUM(ib.quantityavailable) AS available "
            "FROM inventoryBalance ib JOIN item ON item.id = ib.item "
            f"{where} GROUP BY item.itemid"
        )
        return {row["sku"]: int(float(row.get("available") or 0)) for row in rows}

    def fulfillments_since(self, since: str | None, shipping_item_id: str) -> list[Fulfillment]:
        """Shipped item fulfillments for sales orders this tool created.

        since is a YYYY-MM-DD date compared against lastmodifieddate.
        """
        date_filter = (
            f"AND f.lastmodifieddate >= TO_DATE({sql_string(since)}, 'YYYY-MM-DD') "
            if since
            else ""
        )
        # Status 'C' is Shipped for ItemShip. Fulfillment lines point back at the
        # sales order through transactionline.createdfrom. COGS lines are excluded,
        # and so is the shipping item in case it is set to "can be fulfilled".
        line_rows = self.suiteql(
            "SELECT f.id AS fulfillment_id, so.externalid AS so_external_id, "
            "BUILTIN.DF(f.shipmethod) AS ship_method, item.itemid AS sku, "
            "ABS(tl.quantity) AS quantity "
            "FROM transaction f "
            "JOIN transactionline tl ON tl.transaction = f.id "
            "JOIN transaction so ON so.id = tl.createdfrom "
            "JOIN item ON item.id = tl.item "
            "WHERE f.type = 'ItemShip' AND f.status = 'C' "
            "AND tl.mainline = 'F' AND tl.iscogs = 'F' "
            f"AND tl.item <> {int(shipping_item_id)} "
            "AND so.externalid LIKE 'shopify-order-%' "
            f"{date_filter}"
            "ORDER BY f.id"
        )
        by_id: dict[str, Fulfillment] = {}
        for row in line_rows:
            fid = str(row["fulfillment_id"])
            if fid not in by_id:
                by_id[fid] = Fulfillment(
                    ns_fulfillment_id=fid,
                    shopify_order_id=row["so_external_id"].removeprefix("shopify-order-"),
                    tracking_number=None,
                    carrier=carrier_from_ship_method(row.get("ship_method")),
                )
            by_id[fid].lines.append((row["sku"], int(float(row["quantity"]))))
        if not by_id:
            return []

        # Tracking numbers live in their own table, linked to the transaction
        # through trackingnumbermap, not on the fulfillment record itself.
        # Chunked because IN lists are capped at 1000 entries.
        fids = [str(int(fid)) for fid in by_id]
        tracking_rows = []
        for start in range(0, len(fids), 500):
            tracking_rows += self.suiteql(
                "SELECT m.transaction AS fulfillment_id, t.trackingnumber AS tracking_number "
                "FROM trackingnumbermap m JOIN trackingnumber t ON t.id = m.trackingnumber "
                f"WHERE m.transaction IN ({', '.join(fids[start : start + 500])}) ORDER BY t.id"
            )
        for row in tracking_rows:
            fulfillment = by_id.get(str(row["fulfillment_id"]))
            if fulfillment and fulfillment.tracking_number is None:
                fulfillment.tracking_number = row["tracking_number"]
        return list(by_id.values())


def netsuite_client(
    config: Config, transport: httpx.BaseTransport | None = None, sleep=time.sleep
) -> NetSuiteClient:
    auth = NetSuiteAuth(
        realm=config.netsuite_realm,
        consumer_key=config.netsuite_consumer_key,
        consumer_secret=config.netsuite_consumer_secret,
        token_id=config.netsuite_token_id,
        token_secret=config.netsuite_token_secret,
    )
    http = httpx.Client(auth=auth, transport=transport, timeout=60)
    return NetSuiteClient(config.netsuite_base_url, http, sleep=sleep)
