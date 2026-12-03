# netsuite-shopify-sync

A small Shopify to NetSuite sync for shops that are not ready for Celigo or another
iPaaS. One Python package, one runtime dependency (`httpx`), run from cron.

- Paid Shopify orders become NetSuite sales orders. The customer is upserted first.
- Shipped NetSuite item fulfillments become Shopify fulfillments, with tracking.
- NetSuite available quantities are pushed to one Shopify location.

Every step has a `--dry-run`, retries throttling and gateway errors with backoff, and is
safe to rerun: a second run never posts the same order or fulfillment twice.

## What it does not do

Be clear on these before you rely on it:

- **Taxes.** No tax lines are sent. NetSuite calculates tax from its own setup (SuiteTax or
  legacy tax codes), so the NetSuite total can differ from Shopify's. Compare totals on a
  sample of real orders before go-live.
- **Refunds, returns, exchanges, credit memos.** Not handled. A refund after sync has to be
  handled in NetSuite by hand.
- **Payments.** It creates sales orders only. No customer deposits, cash sales or invoices.
- **Multi-currency.** Prices are sent as plain numbers; NetSuite applies the customer's
  currency. Run one currency.
- **Bundles and kits.** Each Shopify line must map to one NetSuite item by SKU.
- **Gift cards.** A gift card line has no SKU, so an order containing one fails (reported,
  not posted).
- **More than one Shopify location.** Inventory and fulfillments use one location.
- **Order edits.** An order is synced once. Edits made in Shopify afterwards are not carried
  over.
- **B2B, draft orders, address books.** Customers get name, email, phone and subsidiary.
  The ship-to address goes on the sales order, not the customer record.
- **Webhooks.** It polls. Run it from cron.

## How it works

Three steps, each a plain function in `sync.py`.

**Orders** (`nss orders`). Lists Shopify orders with `financial_status=paid` updated since the
last cursor. Skips cancelled and not-paid orders. For each remaining order:

1. If the order is in the state file, or NetSuite already has a sales order with external id
   `shopify-order-<shopify order id>`, skip it.
2. Look up every line's SKU in NetSuite (`item.itemid`). If any line has no SKU or an unknown
   SKU, the order fails and nothing is posted for it. The run moves on to the next order.
3. Upsert the customer by external id: `shopify-customer-<id>` for registered customers,
   `shopify-guest-<first 12 hex of sha1(lowercased email)>` for guest checkouts, and
   `shopify-order-customer-<order id>` if there is no email either.
4. Create the sales order. Line rate is the line price less its allocated discounts, divided
   by quantity, rounded to cents. Shipping is one extra line on `NETSUITE_SHIPPING_ITEM_ID`.
   `otherRefNum` is the Shopify order name (`#1001`).
5. Write the order to the state file immediately.

**Fulfillments** (`nss fulfillments`). Reads shipped item fulfillments from NetSuite (SuiteQL)
whose sales order external id starts with `shopify-order-`. For each one not already in the
state file, it reads the Shopify order's fulfillment orders, matches NetSuite lines to open
fulfillment order lines at `SHOPIFY_LOCATION_ID` by SKU, and posts one fulfillment with the
tracking number and a best-effort carrier name. If Shopify has nothing left open (someone
fulfilled it by hand), it is recorded as `already-fulfilled` and nothing is posted.

**Inventory** (`nss inventory`). Reads available quantity per SKU from NetSuite, reads the
current Shopify levels for the matching inventory items, and only sets the ones that differ.
SKUs that exist in NetSuite but not in Shopify are reported as unmatched and skipped.

`nss all` runs orders, then fulfillments, then inventory.

### Idempotency and cursors

Two things stop double posting:

- **External ids in NetSuite.** The sales order external id is derived from the Shopify
  order id, and the tool checks for it before creating. NetSuite also enforces unique
  external ids per record type, so a duplicate create fails instead of posting twice.
- **The state file** (`state.json`). Records every synced order and fulfillment. It saves
  after each successful write, so a crash mid-run loses at most the item in flight.

If you delete the state file, orders are still protected by the NetSuite external id check.
Fulfillments fall back to Shopify's own fulfillment order status: already fulfilled lines are
not posted again.

Cursors only move forward when a step finishes with no failures. If one order fails, the next
run re-reads the same window, skips everything already synced and retries the failure. Fix the
cause (usually a missing SKU in NetSuite) and the next run picks it up.

The fulfillment cursor is a date, set to the day before the last clean run. NetSuite compares
`lastmodifieddate` in the account's timezone, so a day of overlap is the simple way to not
miss anything. The re-read is cheap because the state file filters it.

### Retries

Requests are retried on 408, 429, 502, 503, 504 and connection errors, up to 6 attempts with
exponential backoff and jitter (1s base, 60s cap). A `Retry-After` header is honored,
including Shopify's fractional seconds. NetSuite returns 429 with `CONCURRENCY_LIMIT_EXCEEDED`
when the account's concurrent request slots are used up, which is common if other
integrations share the account. Every retry to NetSuite is signed again with a fresh nonce and
timestamp. Other 4xx responses are not retried; the error includes the status and the start
of the response body.

Retrying a POST that timed out can mean sending it twice. For sales orders the second attempt
is rejected by NetSuite's unique external id and the next run finds the order and records it.
For fulfillments the second attempt is rejected because the lines are no longer open, and the
next run records it as already fulfilled. Either way it shows up as one `FAILED` line, not a
duplicate.

## Setup

### NetSuite

1. **Setup > Company > Enable Features > SuiteCloud**: enable *REST Web Services* and
   *Token-Based Authentication*.
2. **Setup > Integration > Manage Integrations > New**: check *Token-Based Authentication*,
   uncheck the authorization code grant flows. Save and copy the consumer key and secret;
   they are shown once.
3. **Setup > Users/Roles > Manage Roles > New**: a role for this integration only. Minimum
   permissions:
   - Transactions: Sales Order (Create), Item Fulfillment (View), Find Transaction (View)
   - Lists: Customers (Edit), Items (View), Locations (View), Subsidiaries (View, OneWorld only)
   - Setup: REST Web Services (Full), Log in using Access Tokens (Full)
   - Reports: SuiteAnalytics Workbook (View), which SuiteQL needs
4. Assign the role to a user (an integration user, not a person who might leave).
5. **Setup > Users/Roles > Access Tokens > New**: pick the integration, user and role. Copy
   the token id and secret.
6. Create or pick a non-inventory or service item for shipping and note its internal id.

Test against a sandbox first (`NETSUITE_ACCOUNT_ID=1234567_SB1`).

### Shopify

Create a custom app for the store and install it to get an Admin API access token. Shopify has
been moving custom app creation from the store admin to the Dev Dashboard, so follow the
current flow. Scopes:

- `read_orders`
- `read_products`
- `read_inventory`, `write_inventory`
- `read_merchant_managed_fulfillment_orders`, `write_merchant_managed_fulfillment_orders`
- `read_all_orders`, only if you need orders older than 60 days (Shopify approves this
  separately)

Find the location id under **Settings > Locations** (the number at the end of the URL).

`SHOPIFY_API_VERSION` defaults to `2025-10`. Shopify retires API versions on a schedule;
check their list of supported versions and bump it when needed.

## Configuration

All configuration is environment variables. Missing required variables are reported together
at startup (exit code 2).

| Variable | Required | Notes |
| --- | --- | --- |
| `NETSUITE_ACCOUNT_ID` | yes | `1234567`, or `1234567_SB1` for a sandbox |
| `NETSUITE_CONSUMER_KEY` | yes | From the integration record |
| `NETSUITE_CONSUMER_SECRET` | yes | From the integration record |
| `NETSUITE_TOKEN_ID` | yes | From the access token |
| `NETSUITE_TOKEN_SECRET` | yes | From the access token |
| `NETSUITE_SHIPPING_ITEM_ID` | yes | Internal id of the item used for the shipping line |
| `NETSUITE_SUBSIDIARY_ID` | no | Set on customers and sales orders. Needed in OneWorld |
| `NETSUITE_LOCATION_ID` | no | Set on sales order lines, and the inventory read is limited to it. If unset, inventory is summed across locations |
| `SHOPIFY_SHOP_DOMAIN` | yes | `your-shop.myshopify.com` |
| `SHOPIFY_ACCESS_TOKEN` | yes | Admin API access token |
| `SHOPIFY_API_VERSION` | no | Default `2025-10` |
| `SHOPIFY_LOCATION_ID` | yes | The one location for inventory and fulfillments |
| `SYNC_STATE_PATH` | no | Default `./state.json` |

Copy `.env.example` to `.env`. There is no dotenv loader; export the file in your shell:

```sh
set -a; . ./.env; set +a
```

## Install and run

```sh
python3 -m venv .venv
.venv/bin/pip install .
set -a; . ./.env; set +a

.venv/bin/nss orders --dry-run --since 2026-11-01T00:00:00Z
.venv/bin/nss orders --since 2026-11-01T00:00:00Z
.venv/bin/nss all
```

`python -m netsuite_shopify_sync` works too. On the first run, pass `--since`, otherwise
Shopify returns every paid order it will give you (the last 60 days without
`read_all_orders`). After that the saved cursor is used.

Exit codes: 0 if everything succeeded, 1 if any order, fulfillment or SKU failed, 2 for
configuration or state file errors.

### Cron

```cron
*/15 * * * * cd /opt/nss && set -a && . ./.env && set +a && flock -n /tmp/nss.lock .venv/bin/nss all >> /var/log/nss.log 2>&1
```

Use `flock` (or equivalent) so two runs never overlap. Watch the exit code or grep the log for
`FAILED`; nothing else will tell you something went wrong.

## Worked example

`nss all --dry-run` against the test fixtures (fake shop "Harbor Goods Co"). Generate it
yourself with `python tests/dry_run_example.py`; a test keeps this block in sync with the code.

```text
DRY-RUN upsert customer shopify-customer-7770001
DRY-RUN create salesorder shopify-order-5550001 (#1001) customer shopify-customer-7770001 lines=2 total=60.95
DRY-RUN upsert customer shopify-guest-7e19055ec7d1
DRY-RUN create salesorder shopify-order-5550002 (#1002) customer shopify-guest-7e19055ec7d1 lines=1 total=27.00
skip order shopify-order-5550003 (#1003): financial_status=pending
skip order shopify-order-5550004 (#1004): cancelled
FAILED order shopify-order-5550005 (#1005): unknown SKU HG-OLD-99
DRY-RUN summary orders: created=2 already_synced=0 skipped=2 failed=1
DRY-RUN create fulfillment 8801 -> shopify order 5550001 lines=2 tracking=UPS 1Z999AA10123456784
skip fulfillment 8802 for order 5550002: already fulfilled in Shopify
DRY-RUN summary fulfillments: created=1 already_synced=0 already_fulfilled=1 failed=0
skip inventory HG-WHOLESALE-KIT: not in Shopify
DRY-RUN set inventory HG-MUG-01 40 -> 42
DRY-RUN summary inventory: updated=1 unchanged=2 unmatched=1 failed=0
```

Order #1001 is two mugs at 18.00 and a tote at 24.00 with a 10% code: mugs go over at 16.20
each, the tote at 21.60, plus 6.95 shipping, for 60.95 before tax. Shopify's 64.19 includes
3.24 tax that NetSuite will calculate on its own. In dry-run mode `created` means "would
create".

## Unverified against a live account

The NetSuite side was written from Oracle's REST and SuiteQL documentation and checked against
recorded-style fixtures, not against a live sandbox. Run it in a sandbox with `--dry-run`, then
with a handful of real orders, before pointing it at production. Specifically check:

- **Sales order fields**: `entity` referenced as `{"externalId": ...}`, `tranDate`,
  `otherRefNum`, `memo`, `subsidiary`, `location`, and line fields `item`, `quantity`,
  `rate`, `price: {"id": "-1"}` (custom price level, so NetSuite keeps our rate instead of the
  item's base price).
- **Ship-to address**: sent as a `shippingAddress` subrecord with `addressee`, `addr1`,
  `addr2`, `city`, `state`, `zip` and `country: {"id": "US"}`. The field names and the
  country format are the most likely things to need adjusting.
- **Customer upsert**: `PUT customer/eid:<id>` with `isPerson`, `firstName`, `lastName` (or
  `companyName` when there is no name), `email`, `phone`, `subsidiary`. Your account may have
  required custom fields or a customer form that rejects this.
- **Item lookup**: `SELECT id FROM item WHERE itemid = '<sku>'`. This assumes SKU equals
  NetSuite's item name/number. Matrix child items and accounts that keep SKU in a custom field
  or UPC will need a different query.
- **Inventory query**: sums `quantityavailable` from `inventoryBalance`, which depends on
  Multi-Location Inventory. Without MLI the right source may be the item record itself.
- **Fulfillment query**: `transaction.type = 'ItemShip'`, `status = 'C'` (shipped), the link
  to the sales order through `transactionline.createdfrom`, `mainline = 'F'`, `iscogs = 'F'`,
  `ABS(quantity)`, excluding the shipping item, and `BUILTIN.DF(shipmethod)` for the carrier.
- **Tracking numbers**: read from `trackingnumbermap` joined to `trackingnumber`. Only the first
  tracking number is sent to Shopify, and a number added to the fulfillment after it was
  synced is not sent at all.
- **Role permissions**: the list above is the minimum I expect; SuiteQL in particular can fail
  with a permissions error that names a record you did not think it touched.
- **Shopify token**: the tool expects a long-lived Admin API access token. If your app setup
  only issues short-lived tokens, you will need to add a token refresh.

## When to graduate to Celigo

This tool is the right call when you have one Shopify store, one warehouse location, tens to a
low few hundred orders a day, a simple catalog where SKU equals NetSuite item name, someone on
staff who can read a Python traceback, and you want to stop keying orders by hand without
signing a license.

Move to Celigo (or a similar iPaaS) when one or more of these is true:

- **Volume.** Past a few hundred orders a day, a 15-minute polling window starts to feel slow,
  and NetSuite concurrency limits start to bite, especially when other integrations share the
  account.
- **More than one channel.** A second Shopify store, Amazon, a wholesale portal. Each one
  multiplies the mapping and the edge cases.
- **Returns and money movement.** Refunds, returns, exchanges, credit memos, customer
  deposits, payouts reconciliation.
- **Taxes and currency.** You need Shopify's tax to land exactly in NetSuite, or you sell in
  more than one currency.
- **Catalog complexity.** Bundles and kits, matrix items, multiple fulfillment locations with
  routing rules.
- **Operations.** You want a dashboard of failed records, a replay button, alerting and vendor
  support, and more than one person needs to operate the integration.
- **Audit and compliance.** Someone needs a record of who changed what in the integration, and
  when.

What you give up by staying on a script: no dashboard, no replay UI, no vendor to call. You own
the on-call, the log monitoring and the API version upgrades. What Celigo costs you: a yearly
license, implementation time, and learning its flows and its own failure modes. Its prebuilt
Shopify-NetSuite integration app covers much more than this does, and you will configure
around its opinions instead of editing code.

## Development

```sh
python3 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/ruff check . && .venv/bin/ruff format --check . && .venv/bin/pytest -q
```

Tests run offline against JSON fixtures in `tests/fixtures/` through `httpx.MockTransport`.
No test touches the network.

## License

MIT. See `LICENSE`.
