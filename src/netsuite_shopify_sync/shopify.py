"""Shopify Admin REST client: orders, inventory levels, fulfillment orders."""

import time
from collections.abc import Iterator

import httpx

from .config import Config
from .http import request_with_retry

PAGE_LIMIT = 250
INVENTORY_ID_CHUNK = 50


class ShopifyClient:
    def __init__(self, base_url: str, http: httpx.Client, location_id: str, sleep=time.sleep):
        self.base_url = base_url
        self.http = http
        self.location_id = int(location_id)
        self.sleep = sleep

    def _request(self, method: str, path_or_url: str, **kwargs) -> httpx.Response:
        url = (
            path_or_url if path_or_url.startswith("https://") else f"{self.base_url}/{path_or_url}"
        )
        return request_with_retry(self.http, method, url, sleep=self.sleep, **kwargs)

    def _paginate(self, path: str, params: dict, key: str) -> Iterator[dict]:
        # The next-page URL carries page_info and limit. Shopify rejects requests
        # that repeat the original filters alongside page_info, so follow it as-is.
        response = self._request("GET", path, params=params)
        while True:
            yield from response.json()[key]
            next_url = response.links.get("next", {}).get("url")
            if not next_url:
                return
            response = self._request("GET", next_url)

    def list_paid_orders(self, updated_at_min: str | None) -> list[dict]:
        params = {"status": "any", "financial_status": "paid", "limit": PAGE_LIMIT}
        if updated_at_min:
            params["updated_at_min"] = updated_at_min
        return list(self._paginate("orders.json", params, "orders"))

    def get_order(self, order_id: str) -> dict:
        response = self._request("GET", f"orders/{order_id}.json")
        return response.json()["order"]

    def inventory_item_ids_by_sku(self) -> dict[str, int]:
        params = {"fields": "id,variants", "limit": PAGE_LIMIT}
        return {
            variant["sku"]: variant["inventory_item_id"]
            for product in self._paginate("products.json", params, "products")
            for variant in product["variants"]
            if variant.get("sku")
        }

    def available_by_inventory_item(self, inventory_item_ids: list[int]) -> dict[int, int | None]:
        levels: dict[int, int | None] = {}
        for start in range(0, len(inventory_item_ids), INVENTORY_ID_CHUNK):
            chunk = inventory_item_ids[start : start + INVENTORY_ID_CHUNK]
            params = {
                "location_ids": self.location_id,
                "inventory_item_ids": ",".join(str(i) for i in chunk),
                "limit": PAGE_LIMIT,
            }
            for level in self._paginate("inventory_levels.json", params, "inventory_levels"):
                levels[level["inventory_item_id"]] = level["available"]
        return levels

    def set_available(self, inventory_item_id: int, available: int) -> None:
        body = {
            "location_id": self.location_id,
            "inventory_item_id": inventory_item_id,
            "available": available,
        }
        self._request("POST", "inventory_levels/set.json", json=body)

    def fulfillment_orders(self, order_id: str) -> list[dict]:
        response = self._request("GET", f"orders/{order_id}/fulfillment_orders.json")
        return response.json()["fulfillment_orders"]

    def create_fulfillment(self, fulfillment: dict) -> dict:
        response = self._request("POST", "fulfillments.json", json={"fulfillment": fulfillment})
        return response.json()["fulfillment"]


def shopify_client(
    config: Config, transport: httpx.BaseTransport | None = None, sleep=time.sleep
) -> ShopifyClient:
    http = httpx.Client(
        headers={"X-Shopify-Access-Token": config.shopify_access_token},
        transport=transport,
        timeout=60,
    )
    return ShopifyClient(config.shopify_base_url, http, config.shopify_location_id, sleep=sleep)
