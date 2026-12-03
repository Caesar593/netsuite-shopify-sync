import os
from collections.abc import Mapping
from dataclasses import dataclass

REQUIRED = (
    "NETSUITE_ACCOUNT_ID",
    "NETSUITE_CONSUMER_KEY",
    "NETSUITE_CONSUMER_SECRET",
    "NETSUITE_TOKEN_ID",
    "NETSUITE_TOKEN_SECRET",
    "NETSUITE_SHIPPING_ITEM_ID",
    "SHOPIFY_SHOP_DOMAIN",
    "SHOPIFY_ACCESS_TOKEN",
    "SHOPIFY_LOCATION_ID",
)
# Interpolated into SuiteQL or request bodies, so they must be plain numbers.
NUMERIC = (
    "NETSUITE_SHIPPING_ITEM_ID",
    "NETSUITE_SUBSIDIARY_ID",
    "NETSUITE_LOCATION_ID",
    "SHOPIFY_LOCATION_ID",
)


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    netsuite_account_id: str
    netsuite_consumer_key: str
    netsuite_consumer_secret: str
    netsuite_token_id: str
    netsuite_token_secret: str
    netsuite_shipping_item_id: str
    shopify_shop_domain: str
    shopify_access_token: str
    shopify_location_id: str
    netsuite_subsidiary_id: str | None = None
    netsuite_location_id: str | None = None
    shopify_api_version: str = "2025-10"
    sync_state_path: str = "./state.json"

    @property
    def netsuite_realm(self) -> str:
        return self.netsuite_account_id.upper()

    @property
    def netsuite_base_url(self) -> str:
        # Sandbox ids look like 1234567_SB1; the hostname form is 1234567-sb1.
        host = self.netsuite_account_id.lower().replace("_", "-")
        return f"https://{host}.suitetalk.api.netsuite.com/services/rest"

    @property
    def shopify_base_url(self) -> str:
        return f"https://{self.shopify_shop_domain}/admin/api/{self.shopify_api_version}"


def load_config(env: Mapping[str, str] | None = None) -> Config:
    env = os.environ if env is None else env

    def get(name: str) -> str | None:
        value = env.get(name, "").strip()
        return value or None

    missing = [name for name in REQUIRED if not get(name)]
    if missing:
        raise ConfigError("missing required environment variables: " + ", ".join(missing))
    not_numeric = [name for name in NUMERIC if get(name) and not get(name).isdigit()]
    if not_numeric:
        raise ConfigError("must be numeric internal ids: " + ", ".join(not_numeric))

    return Config(
        **{name.lower(): get(name) for name in REQUIRED},
        netsuite_subsidiary_id=get("NETSUITE_SUBSIDIARY_ID"),
        netsuite_location_id=get("NETSUITE_LOCATION_ID"),
        shopify_api_version=get("SHOPIFY_API_VERSION") or "2025-10",
        sync_state_path=get("SYNC_STATE_PATH") or "./state.json",
    )
