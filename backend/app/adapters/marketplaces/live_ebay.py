import json
import logging
import urllib.request
import urllib.parse
import urllib.error
import base64
import time
from typing import Dict, Any, Optional, List
from decimal import Decimal

from app.adapters.marketplaces.base import MarketplaceAdapter

logger = logging.getLogger(__name__)

class LiveEBayAdapter(MarketplaceAdapter):
    """
    Live eBay Sell REST API Adapter.
    Connects directly to eBay Sell Inventory API (Sandbox or Production).
    Supports token refresh, inventory item management, stock sync, and price updates.
    """

    def __init__(self, credentials: Optional[Dict[str, Any]] = None, config: Optional[Dict[str, Any]] = None):
        super().__init__(credentials, config)
        self.credentials = credentials or {}
        self.app_id = self.credentials.get("app_id") or ""
        self.cert_id = self.credentials.get("cert_id") or ""
        self.dev_id = self.credentials.get("dev_id") or ""
        self.user_token = self.credentials.get("user_token") or ""
        self.refresh_token = self.credentials.get("refresh_token") or ""

        # Environment: sandbox by default
        env = (self.credentials.get("environment") or "sandbox").lower()
        self.environment = "production" if env == "production" else "sandbox"

        if self.environment == "production":
            self.base_url = "https://api.ebay.com"
            self.oauth_url = "https://api.ebay.com/identity/v1/oauth2/token"
        else:
            self.base_url = "https://api.sandbox.ebay.com"
            self.oauth_url = "https://api.sandbox.ebay.com/identity/v1/oauth2/token"

    def _get_auth_header(self) -> Dict[str, str]:
        """Returns HTTP headers for authenticated eBay REST requests."""
        token = self.user_token.replace("Bearer ", "").strip()
        return {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "Content-Language": "en-US",
            "Accept": "application/json"
        }

    def _refresh_access_token_if_needed(self) -> bool:
        """Exchanges refresh_token for a new user access token and persists it."""
        if not self.refresh_token or not self.app_id or not self.cert_id:
            return False

        try:
            auth_str = base64.b64encode(f"{self.app_id}:{self.cert_id}".encode()).decode()
            data = urllib.parse.urlencode({
                "grant_type": "refresh_token",
                "refresh_token": self.refresh_token,
            }).encode()

            req = urllib.request.Request(
                self.oauth_url,
                data=data,
                headers={
                    "Authorization": f"Basic {auth_str}",
                    "Content-Type": "application/x-www-form-urlencoded"
                }
            )
            with urllib.request.urlopen(req, timeout=10) as resp:
                result = json.loads(resp.read().decode())
                if "access_token" in result:
                    self.user_token = result["access_token"]
                    self.credentials["user_token"] = self.user_token
                    logger.info("Successfully refreshed eBay OAuth user token")

                    try:
                        from app.core.database import SessionLocal
                        from app.models.marketplace import Marketplace
                        from app.core.security import encrypt_credential
                        db = SessionLocal()
                        m = db.query(Marketplace).filter(Marketplace.adapter_class == "LiveEBayAdapter").first()
                        if m:
                            creds = self.credentials.copy()
                            creds["user_token"] = self.user_token
                            m.credentials_encrypted = encrypt_credential(json.dumps(creds))
                            db.commit()
                        db.close()
                    except Exception as save_err:
                        logger.warning(f"Could not persist refreshed eBay token to DB: {save_err}")

                    return True
        except Exception as e:
            logger.warning(f"Could not refresh eBay token: {e}")
        return False

    def test_connection(self) -> bool:
        """Pings eBay Sell Inventory API to verify live token and connectivity."""
        url = f"{self.base_url}/sell/inventory/v1/inventory_item?limit=1"
        try:
            req = urllib.request.Request(url, headers=self._get_auth_header())
            with urllib.request.urlopen(req, timeout=8) as resp:
                if resp.status == 200:
                    return True
        except urllib.error.HTTPError as err:
            if err.code == 401:
                # Try refreshing token and retry once
                if self._refresh_access_token_if_needed():
                    req2 = urllib.request.Request(url, headers=self._get_auth_header())
                    with urllib.request.urlopen(req2, timeout=8) as resp2:
                        return resp2.status == 200
                if not self.refresh_token:
                    raise PermissionError(
                        "Your eBay OAuth User Token has expired (access tokens strictly expire after 2 hours). "
                        "To fix this permanently, open eBay Developer Portal (User Tokens -> OAuth), "
                        "copy your Refresh Token, and paste it into Connect Stores -> eBay -> Edit Keys."
                    )
                raise PermissionError(
                    f"eBay Live API Authorization Error (401): {err.reason}. "
                    "Your Refresh Token or User Token could not be verified by eBay."
                )
            if err.code == 429:
                retry_after = err.headers.get("Retry-After") if err.headers else None
                raise ConnectionError(f"eBay API Rate Limit Exceeded (429). Retry-After: {retry_after or 'unspecified'}s.")
            raise ConnectionError(f"eBay API error (HTTP {err.code}): {err.reason}")
        except Exception as err:
            raise ConnectionError(f"eBay server unreachable: {err}")
        return True

    def create_listing(
        self,
        sku: str,
        title: str,
        description: str,
        price: Decimal,
        quantity: int,
        image_urls: Optional[list] = None
    ) -> Dict[str, Any]:
        """
        Creates/replaces live inventory item on eBay (PUT /sell/inventory/v1/inventory_item/{sku}).
        Fulfills real eBay inventory creation.
        """
        # Ensure connection / valid token
        self.test_connection()

        # Extract brand for eBay required item specifics
        brand = getattr(self, "product_brand", None) or "Generic"
        t_lower = (title or "").lower()
        if brand != "Generic":
            pass
        elif "anker" in t_lower:
            brand = "Anker"
        elif "corsair" in t_lower:
            brand = "Corsair"
        elif "samsung" in t_lower:
            brand = "Samsung"
        elif "logitech" in t_lower:
            brand = "Logitech"

        url = f"{self.base_url}/sell/inventory/v1/inventory_item/{urllib.parse.quote(sku)}"
        payload = {
            "availability": {
                "shipToLocationAvailability": {
                    "quantity": int(quantity)
                }
            },
            "condition": "NEW",
            "product": {
                "title": (title or "Product")[:80],
                "description": description or title,
                "aspects": {
                    "Brand": [brand],
                    "Type": ["Electronics"]
                },
                "imageUrls": (image_urls or [])[:12]
            }
        }

        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="PUT", headers=self._get_auth_header())

        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=12) as resp:
                    logger.info(f"Live eBay item PUT returned HTTP {resp.status} for SKU {sku}")
                    break
            except urllib.error.HTTPError as e:
                err_body = e.read().decode()
                if e.code in (500, 502, 503) and attempt == 0:
                    logger.warning(f"eBay returned transient HTTP {e.code}, retrying in 1.5s...")
                    time.sleep(1.5)
                    continue
                logger.error(f"eBay create_listing HTTP {e.code}: {err_body}")
                raise RuntimeError(f"eBay API error {e.code}: {err_body}")

        # Automatically publish live consumer offer to assign real eBay Item Number
        live_listing_id = self._publish_offer_if_possible(sku, price, quantity)
        external_id = live_listing_id

        return {
            "external_listing_id": external_id,
            "sku": sku,
            "title": title,
            "price": Decimal(str(price)),
            "quantity": int(quantity),
            "status": "ACTIVE",
            "marketplace": f"eBay ({self.environment.title()})",
            "published_at": time.time(),
            "live_synced": True
        }

    def _publish_offer_if_possible(self, sku: str, price: Decimal, quantity: int) -> Optional[str]:
        """Attempts to create and publish a live consumer offer on eBay, returning listingId."""
        try:
            # 1. Ensure default warehouse location exists
            loc_url = f"{self.base_url}/sell/inventory/v1/location/default_warehouse"
            loc_req = urllib.request.Request(
                loc_url,
                data=json.dumps({
                    "name": "Main Warehouse",
                    "location": {
                        "address": {
                            "addressLine1": "100 Main St",
                            "city": "Dallas",
                            "stateOrProvince": "TX",
                            "postalCode": "75201",
                            "country": "US"
                        }
                    },
                    "locationTypes": ["WAREHOUSE"]
                }).encode(),
                method="POST",
                headers=self._get_auth_header()
            )
            try:
                with urllib.request.urlopen(loc_req, timeout=8):
                    pass
            except Exception:
                pass

            # 2. Use seller's active fulfillment, payment, and return policies
            fulfillment_id = getattr(self, "fulfillment_policy_id", None) or "137419252015"
            payment_id = "240485170015"
            return_id = "246630508015"

            # 3. Create the offer, or update the one already there for this SKU
            offer_payload = {
                "sku": sku,
                "marketplaceId": "EBAY_US",
                "format": "FIXED_PRICE",
                "availableQuantity": max(1, int(quantity)),
                "categoryId": "123417",
                "listingPolicies": {
                    "fulfillmentPolicyId": fulfillment_id,
                    "paymentPolicyId": payment_id,
                    "returnPolicyId": return_id
                },
                "pricingSummary": {
                    "price": {
                        "value": str(Decimal(str(price)).quantize(Decimal("0.01"))),
                        "currency": "USD"
                    }
                },
                "merchantLocationKey": "default_warehouse"
            }
            existing = self._find_offer(sku)
            if existing:
                offer_id = existing["offerId"]
                self._api("PUT", f"/sell/inventory/v1/offer/{offer_id}", offer_payload)
                listing_id = (existing.get("listing") or {}).get("listingId")
                if existing.get("status") == "PUBLISHED" and listing_id:
                    return str(listing_id)
            else:
                offer_id = self._api("POST", "/sell/inventory/v1/offer", offer_payload).get("offerId")

            # 4. Publish offer to make it active on eBay
            listing_id = self._api("POST", f"/sell/inventory/v1/offer/{offer_id}/publish").get("listingId")
            if not listing_id:
                raise RuntimeError("eBay accepted the request but returned no listing number.")
            logger.info(f"Successfully published live eBay offer! Listing ID: {listing_id}")
            return str(listing_id)
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"eBay did not publish the listing (HTTP {err.code}): {detail}") from err

    def _api(self, method: str, path: str, payload: Optional[dict] = None) -> dict:
        self._refresh_access_token_if_needed()
        data = json.dumps(payload).encode() if payload is not None else (b"" if method == "POST" else None)
        req = urllib.request.Request(self.base_url + path, data=data, method=method, headers=self._get_auth_header())
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode("utf-8")
            return json.loads(body) if body.strip() else {}

    def _find_offer(self, sku: str) -> Optional[dict]:
        try:
            offers = self._api("GET", f"/sell/inventory/v1/offer?sku={urllib.parse.quote(sku, safe='')}").get("offers")
        except urllib.error.HTTPError as err:
            if err.code == 404:
                return None
            raise
        return offers[0] if offers else None

    # ── Handling time (eBay keeps it on the shipping policy) ──

    def list_shipping_policies(self) -> list:
        data = self._api("GET", "/sell/account/v1/fulfillment_policy?marketplace_id=EBAY_US")
        return [
            {
                "id": p.get("fulfillmentPolicyId"),
                "name": p.get("name"),
                "handling_days": (p.get("handlingTime") or {}).get("value"),
            }
            for p in data.get("fulfillmentPolicies", [])
        ]

    def set_policy_handling_days(self, policy_id: str, days: int) -> None:
        """Changes handling time on a shipping policy. Affects EVERY listing that uses it."""
        path = f"/sell/account/v1/fulfillment_policy/{urllib.parse.quote(str(policy_id), safe='')}"
        try:
            policy = self._api("GET", path)
            policy.pop("fulfillmentPolicyId", None)
            policy["handlingTime"] = {"value": int(days), "unit": "DAY"}
            self._api("PUT", path, policy)
        except urllib.error.HTTPError as err:
            detail = err.read().decode("utf-8", errors="replace")
            raise RuntimeError(f"eBay refused the handling time change (HTTP {err.code}): {detail}") from err

    def set_handling_days(self, sku: str, days: int) -> None:
        """Moves one listing to a shipping policy that has this handling time."""
        policy = next((p for p in self.list_shipping_policies() if p["handling_days"] == int(days)), None)
        if not policy:
            raise ValueError(
                f"No eBay shipping policy has {days} day(s) handling time. Create one in eBay "
                "(Account settings > Business policies), or change your policy's time on the Rules page."
            )
        offer = self._find_offer(sku)
        if not offer:
            raise ValueError(f"eBay has no offer for SKU {sku}, so its handling time can't be set from here.")
        offer.setdefault("listingPolicies", {})["fulfillmentPolicyId"] = policy["id"]
        body = {k: v for k, v in offer.items() if k not in ("offerId", "listing", "status")}
        self._api("PUT", f"/sell/inventory/v1/offer/{offer['offerId']}", body)

    def update_inventory(self, external_listing_id: str, sku: str, quantity: int) -> bool:
        """Updates live stock quantity on eBay (PUT /sell/inventory/v1/inventory_item/{sku})."""
        self.test_connection()
        url = f"{self.base_url}/sell/inventory/v1/inventory_item/{urllib.parse.quote(sku)}"
        payload = {
            "availability": {
                "shipToLocationAvailability": {
                    "quantity": max(0, int(quantity))
                }
            }
        }
        data = json.dumps(payload).encode("utf-8")
        req = urllib.request.Request(url, data=data, method="PUT", headers=self._get_auth_header())

        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status in (200, 204)
        except Exception as e:
            logger.error(f"Failed to update eBay live inventory for SKU {sku}: {e}")
            raise e

    def update_price(self, external_listing_id: str, sku: str, price: Decimal) -> bool:
        """
        Updates selling price on eBay by finding the active offer for this SKU
        and PATCHing its pricingSummary (price lives on the offer, not the
        inventory item, in eBay's Sell Inventory API).
        """
        self.test_connection()
        actual_sku = sku or external_listing_id.replace("ebay_live_", "").replace("ebay_listing_", "")

        try:
            offer_lookup_url = f"{self.base_url}/sell/inventory/v1/offer?sku={urllib.parse.quote(actual_sku)}"
            req = urllib.request.Request(offer_lookup_url, headers=self._get_auth_header())
            with urllib.request.urlopen(req, timeout=10) as resp:
                data = json.loads(resp.read().decode())
                offers = data.get("offers", [])
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="ignore")
            logger.error(f"eBay offer lookup failed for SKU {actual_sku} (HTTP {err.code}): {err_body}")
            raise RuntimeError(f"eBay price update failed: could not find offer for SKU {actual_sku} ({err.code})")

        if not offers:
            logger.warning(f"No eBay offer found for SKU {actual_sku}; price not updated.")
            return False

        offer_id = offers[0].get("offerId")
        formatted_price = str(Decimal(str(price)).quantize(Decimal("0.01")))
        patch_url = f"{self.base_url}/sell/inventory/v1/offer/{offer_id}"
        payload = {
            "pricingSummary": {
                "price": {
                    "value": formatted_price,
                    "currency": "USD"
                }
            }
        }

        req = urllib.request.Request(
            patch_url,
            data=json.dumps(payload).encode("utf-8"),
            method="PUT",
            headers=self._get_auth_header()
        )
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                logger.info(f"eBay price updated for SKU {actual_sku} to ${formatted_price} (offer {offer_id})")
                return resp.status in (200, 204)
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="ignore")
            logger.error(f"eBay update_price failed for SKU {actual_sku} (HTTP {err.code}): {err_body}")
            raise RuntimeError(f"eBay price update failed ({err.code}): {err_body}")

    def withdraw_listing(self, external_listing_id: str, sku: Optional[str] = None) -> bool:
        """Withdraws / ends active listing and sets live stock to 0 on eBay."""
        actual_sku = sku or external_listing_id.replace("ebay_live_", "").replace("ebay_listing_", "")
        
        # 1. Withdraw any active published offers for this SKU on eBay
        try:
            offer_lookup_url = f"{self.base_url}/sell/inventory/v1/offer?sku={urllib.parse.quote(actual_sku)}"
            req = urllib.request.Request(offer_lookup_url, headers=self._get_auth_header())
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode())
                offers = data.get("offers", [])
                for off in offers:
                    offer_id = off.get("offerId")
                    if offer_id and off.get("status") != "WITHDRAWN":
                        withdraw_url = f"{self.base_url}/sell/inventory/v1/offer/{offer_id}/withdraw"
                        w_req = urllib.request.Request(withdraw_url, data=b"", method="POST", headers=self._get_auth_header())
                        try:
                            with urllib.request.urlopen(w_req, timeout=10) as w_resp:
                                logger.info(f"Successfully withdrew eBay offer {offer_id} (status {w_resp.status})")
                        except Exception as w_err:
                            logger.warning(f"Could not withdraw eBay offer {offer_id}: {w_err}")
        except Exception as err:
            logger.warning(f"Notice on eBay offer lookup for withdrawal: {err}")

        # 2. Update stock to 0 on eBay inventory item. Must not swallow a real
        # failure here into a fabricated True — the caller would record this
        # listing as WITHDRAWN while eBay still shows it in stock.
        return self.update_inventory(external_listing_id, actual_sku, quantity=0)

    def get_listing(self, external_listing_id: str) -> Dict[str, Any]:
        """Retrieves live item from eBay Inventory API."""
        sku = external_listing_id.replace("ebay_live_", "").replace("ebay_listing_", "")
        url = f"{self.base_url}/sell/inventory/v1/inventory_item/{urllib.parse.quote(sku)}"
        req = urllib.request.Request(url, headers=self._get_auth_header())
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())

    # ── V2: Live Order Management ──

    def fetch_orders(self, since_datetime=None) -> list:
        """
        Fetches unshipped orders from eBay's Sell Fulfillment API, following
        every page.
        GET /sell/fulfillment/v1/order?filter=orderfulfillmentstatus:{NOT_STARTED|IN_PROGRESS}
        """
        filter_str = "orderfulfillmentstatus:{NOT_STARTED|IN_PROGRESS}"
        url = f"{self.base_url}/sell/fulfillment/v1/order?filter={urllib.parse.quote(filter_str)}&limit=50"
        orders: list = []
        for _ in range(20):  # 1000 orders is far beyond one polling window
            data = self._get_orders_page(url)
            orders.extend(self._normalize_order(o) for o in data.get("orders", []))
            url = data.get("next")
            if not url:
                break
        logger.info(f"Fetched {len(orders)} orders from eBay ({self.environment})")
        return orders

    def fetch_orders_by_ids(self, order_ids: list) -> list:
        """Current state of specific orders, including shipped/cancelled ones."""
        orders: list = []
        for i in range(0, len(order_ids), 50):
            ids = ",".join(urllib.parse.quote(str(x), safe="") for x in order_ids[i:i + 50])
            data = self._get_orders_page(f"{self.base_url}/sell/fulfillment/v1/order?orderIds={ids}")
            orders.extend(self._normalize_order(o) for o in data.get("orders", []))
        return orders

    def _get_orders_page(self, url: str, retried: bool = False) -> dict:
        self._refresh_access_token_if_needed()
        try:
            req = urllib.request.Request(url, headers=self._get_auth_header())
            with urllib.request.urlopen(req, timeout=20) as resp:
                return json.loads(resp.read().decode())
        except urllib.error.HTTPError as err:
            if err.code == 401 and not retried and self._refresh_access_token_if_needed():
                return self._get_orders_page(url, retried=True)
            err_body = err.read().decode("utf-8", errors="ignore")
            logger.error(f"eBay fetch_orders failed (HTTP {err.code}): {err_body}")
            raise ConnectionError(f"eBay Orders API error ({err.code}): {err_body}")

    @staticmethod
    def _money(node) -> Decimal:
        return Decimal(str((node or {}).get("value") or "0"))

    @staticmethod
    def _parse_date(value):
        if not value:
            return None
        try:
            from datetime import datetime
            return datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None

    def _normalize_order(self, order: dict) -> dict:
        buyer = order.get("buyer") or {}
        payment = order.get("paymentSummary") or {}
        pricing = order.get("pricingSummary") or {}
        lines = order.get("lineItems") or []
        start = (order.get("fulfillmentStartInstructions") or [{}])[0]
        step = start.get("shippingStep") or {}
        ship_to_ref = step.get("shipTo") or {}
        contact = ship_to_ref.get("contactAddress") or {}
        registration = buyer.get("buyerRegistrationAddress") or {}

        ship_to = {}
        if ship_to_ref:
            ship_to = {
                "name": ship_to_ref.get("fullName", ""),
                "company": ship_to_ref.get("companyName", ""),
                "street": contact.get("addressLine1", ""),
                "street2": contact.get("addressLine2", ""),
                "city": contact.get("city", ""),
                "state": contact.get("stateOrProvince", ""),
                "zip": contact.get("postalCode", ""),
                "country": contact.get("countryCode", "US"),
                "phone": (ship_to_ref.get("primaryPhone") or {}).get("phoneNumber", ""),
                "email": ship_to_ref.get("email", ""),
            }

        collected = sum(
            (self._money(t.get("amount")) for line in lines for t in (line.get("ebayCollectAndRemitTaxes") or [])),
            Decimal("0"),
        )
        other_tax = sum(
            (self._money(t.get("amount")) for line in lines for t in (line.get("taxes") or [])),
            Decimal("0"),
        )
        tax = collected or other_tax

        cancel_state = (order.get("cancelStatus") or {}).get("cancelState")
        payment_status = order.get("orderPaymentStatus")
        if cancel_state == "CANCELED":
            state = "CANCELLED"
        elif payment_status == "FULLY_REFUNDED":
            state = "REFUNDED"
        elif cancel_state == "IN_PROGRESS":
            state = "CANCEL_REQUESTED"
        elif payment_status in ("PENDING", "FAILED"):
            state = "UNPAID"
        elif order.get("orderFulfillmentStatus") == "FULFILLED":
            state = "SHIPPED"
        else:
            state = "OPEN"

        ship_dates = [
            self._parse_date((line.get("lineItemFulfillmentInstructions") or {}).get("shipByDate"))
            for line in lines
        ]
        ship_by = min((d for d in ship_dates if d), default=None)
        paid = (payment.get("payments") or [{}])[0]
        total = self._money(pricing.get("total"))
        fee = self._money(order.get("totalMarketplaceFee"))  # top-level field, not inside pricingSummary

        details = {
            "buyer": {
                "username": buyer.get("username", ""),
                "name": registration.get("fullName") or ship_to.get("name", ""),
                "email": registration.get("email") or ship_to.get("email", ""),
                "phone": (registration.get("primaryPhone") or {}).get("phoneNumber") or ship_to.get("phone", ""),
            },
            "delivery": {
                "service": step.get("shippingServiceCode"),
                "ship_by": ship_by.isoformat() if ship_by else None,
                "deliver_from": start.get("minEstimatedDeliveryDate"),
                "deliver_to": start.get("maxEstimatedDeliveryDate"),
            },
            "payment": {
                "status": payment_status,
                "method": paid.get("paymentMethod"),
                "paid_at": paid.get("paymentDate"),
            },
            "money": {
                "subtotal": str(self._money(pricing.get("priceSubtotal"))),
                "shipping_charged": str(self._money(pricing.get("deliveryCost"))),
                "discount": str(self._money(pricing.get("priceDiscount"))),
                "tax": str(tax),
                "tax_collected_by": "eBay (collected and paid to the state by eBay)" if collected else None,
                "total": str(total),
                "marketplace_fee": str(fee),
                "payout": str(self._money(payment.get("totalDueSeller"))),
                "refunded": str(sum((self._money(r.get("amount")) for r in (payment.get("refunds") or [])), Decimal("0"))),
            },
            "refs": {
                "order_id": order.get("orderId"),
                "sales_record": order.get("salesRecordReference"),
            },
            "buyer_note": order.get("buyerCheckoutNotes"),
        }

        items = [
            {
                "item_id": line.get("lineItemId", ""),
                "listing_ref": line.get("legacyItemId", ""),  # the eBay item number we listed
                "sku": line.get("sku", ""),
                "title": line.get("title", ""),
                "quantity": int(line.get("quantity", 1)),
                # eBay's lineItemCost is for the whole line, not one unit.
                "unit_price": (self._money(line.get("lineItemCost")) / max(1, int(line.get("quantity", 1)))).quantize(Decimal("0.01")),
            }
            for line in lines
        ]

        return {
            "order_id": order.get("orderId", ""),
            "buyer_username": buyer.get("username", ""),
            "buyer_name": ship_to.get("name", ""),
            "shipping_address": ship_to,
            "order_total": total,
            "marketplace_fees": fee,
            "currency": (pricing.get("total") or {}).get("currency", "USD"),
            "ordered_at": self._parse_date(order.get("creationDate")),
            "items": items,
            "details": details,
            "marketplace_state": state,
            "ship_by": ship_by,
            "tax_total": tax,
        }

    def update_tracking(self, marketplace_order_id: str, tracking_number: str, carrier: str,
                        line_item_ids: Optional[List[str]] = None) -> bool:
        """
        Pushes shipment tracking to eBay via Sell Fulfillment API.
        POST /sell/fulfillment/v1/order/{orderId}/shipping_fulfillment
        """
        self._refresh_access_token_if_needed()

        url = f"{self.base_url}/sell/fulfillment/v1/order/{urllib.parse.quote(marketplace_order_id)}/shipping_fulfillment"

        # Map common carrier names to eBay's expected values
        carrier_map = {
            "ups": "UPS",
            "fedex": "FedEx",
            "usps": "USPS",
            "dhl": "DHL",
        }
        ebay_carrier = carrier_map.get(carrier.lower().strip(), carrier) if carrier else "OTHER"

        payload = {
            "trackingNumber": tracking_number,
            "shippingCarrierCode": ebay_carrier,
        }
        if line_item_ids:  # only part of the order is in this parcel
            payload["lineItems"] = [{"lineItemId": line_id} for line_id in line_item_ids]

        try:
            data = json.dumps(payload).encode("utf-8")
            req = urllib.request.Request(url, data=data, method="POST", headers=self._get_auth_header())
            with urllib.request.urlopen(req, timeout=10) as resp:
                logger.info(f"eBay tracking updated for order {marketplace_order_id}: {tracking_number} ({ebay_carrier})")
                return resp.status in (200, 201)
        except urllib.error.HTTPError as err:
            err_body = err.read().decode("utf-8", errors="ignore")
            logger.error(f"eBay update_tracking failed (HTTP {err.code}): {err_body}")
            return False
        except Exception as exc:
            logger.error(f"eBay update_tracking error: {exc}")
            return False

    def acknowledge_order(self, marketplace_order_id: str) -> bool:
        """eBay auto-acknowledges orders. No action needed."""
        return True

