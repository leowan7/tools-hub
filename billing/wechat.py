"""WeChat Pay wallet top-ups, charged in yuan, credited in US dollars.

Stripe's Checkout and Stripe.js domains are blocked in mainland China, so the
visitor's browser never talks to Stripe here. Our server creates and confirms a
PaymentIntent, turns ``next_action.wechat_pay_display_qr_code.data`` into a QR
image itself, and the page polls our own status route.

The Stripe account is Canadian, and WeChat Pay on a Canadian account charges
only CNY or CAD, so the USD amount the visitor picks is converted to CNY when
the quote is made. The USD credit, the CNY charge and the rate ride on the
PaymentIntent metadata; ``webhooks/stripe.py`` credits the stored ``amount_usd``.
"""

from __future__ import annotations

import logging
import math
import re
import time
import xml.etree.ElementTree as ET
from decimal import ROUND_CEILING, Decimal, InvalidOperation
from typing import Optional, Tuple

import requests

from billing.checkout import _stripe_client, validate_topup_amount
from shared.stripe_compat import as_dict

logger = logging.getLogger(__name__)

CHANNEL = "wechat_pay"

# European Central Bank daily reference rate, served free without a key.
_RATE_URL = "https://api.frankfurter.dev/v1/latest?base=USD&symbols=CNY"
# The same reference rate from the bank itself, quoted per euro.
_ECB_URL = "https://www.ecb.europa.eu/stats/eurofxref/eurofxref-daily.xml"
# (connect, read) seconds for each of the three attempts in usd_cny_rate.
_RATE_TIMEOUT = (1, 2)
_RATE_TTL_SECONDS = 3600
# When every source fails, a rate fetched within this long is still used.
_RATE_STALE_SECONDS = 24 * 3600
# A reading outside this band is treated as a broken feed and discarded.
_RATE_MIN = Decimal("5")
_RATE_MAX = Decimal("10")
# A quote shown to the visitor is honoured for this long; after that the visitor picks an amount again.
QUOTE_TTL_SECONDS = 15 * 60

# ponytail: per-process cache; each gunicorn worker fetches once an hour.
_rate_cache: dict = {}


def _frankfurter_rate() -> Tuple[Decimal, str]:
    resp = requests.get(_RATE_URL, timeout=_RATE_TIMEOUT)
    resp.raise_for_status()
    body = resp.json()
    return Decimal(str(body["rates"]["CNY"])), str(body["date"])


def _ecb_rate() -> Tuple[Decimal, str]:
    resp = requests.get(_ECB_URL, timeout=_RATE_TIMEOUT)
    resp.raise_for_status()
    day = ET.fromstring(resp.content).find(".//{*}Cube[@time]")
    per_eur = {cube.get("currency"): cube.get("rate") for cube in day}
    rate = Decimal(per_eur["CNY"]) / Decimal(per_eur["USD"])
    # Four decimals, as Frankfurter publishes USD/CNY.
    return rate.quantize(Decimal("0.0001")), day.attrib["time"]


def usd_cny_rate() -> Tuple[Optional[Decimal], Optional[str]]:
    """Return ``(rate, rate_date)`` for 1 USD in CNY, or ``(None, None)`` if unavailable.

    Tries Frankfurter twice, then the ECB file, then the last rate this process fetched.
    """
    now = time.time()
    if _rate_cache and now - _rate_cache["at"] < _RATE_TTL_SECONDS:
        return _rate_cache["rate"], _rate_cache["date"]
    for fetch in (_frankfurter_rate, _frankfurter_rate, _ecb_rate):
        try:
            rate, rate_date = fetch()
            in_band = _RATE_MIN <= rate <= _RATE_MAX
        except Exception:  # any failure moves on to the next source
            logger.warning("usd_cny_rate: %s failed", fetch.__name__, exc_info=True)
            continue
        if in_band:
            _rate_cache.update(rate=rate, date=rate_date, at=now)
            return rate, rate_date
        logger.error("usd_cny_rate: %s gave %s, outside sanity band", fetch.__name__, rate)
    if _rate_cache and now - _rate_cache["at"] < _RATE_STALE_SECONDS:
        logger.warning("usd_cny_rate: using the rate dated %s", _rate_cache["date"])
        return _rate_cache["rate"], _rate_cache["date"]
    return None, None


def make_quote(amount_usd) -> Tuple[Optional[dict], Optional[str]]:
    """Quote a USD top-up in CNY. Returns ``(quote, None)`` or ``(None, error)``.

    CNY is rounded UP to the fen, so the visitor never pays less than the
    reference-rate equivalent of the credit.
    """
    amount, err = validate_topup_amount(amount_usd)
    if err:
        return None, err
    rate, rate_date = usd_cny_rate()
    if rate is None:
        return None, "Paying in Chinese yuan is unavailable right now. Try again in a few minutes."
    amount_cny = (amount * rate).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
    return {
        "amount_usd": str(amount),
        "amount_cny": str(amount_cny),
        "usd_cny_rate": str(rate),
        "rate_date": rate_date,
        "quoted_at": int(time.time()),
    }, None


_LABELS = {"wechat_pay": "WeChat Pay", "alipay": "Alipay"}


def create_wechat_payment_intent(
    user_id: str, quote: dict
) -> Tuple[Optional[dict], Optional[str]]:
    """Create and confirm a CNY WeChat Pay PaymentIntent for a stored quote."""
    return create_cny_payment_intent(
        user_id, quote, CHANNEL,
        payment_method_options={"wechat_pay": {"client": "web"}},
    )


def create_cny_payment_intent(
    user_id: str, quote: dict, channel: str, **params
) -> Tuple[Optional[dict], Optional[str]]:
    """Create and confirm a CNY PaymentIntent of payment method ``channel`` for a stored quote.

    ``params`` are extra ``PaymentIntent.create`` arguments for that method.
    Returns ``(payment_intent_dict, None)`` or ``(None, error)``.
    """
    label = _LABELS.get(channel)
    if label is None:
        return None, "This payment method is not supported."
    if not user_id or not isinstance(user_id, str):
        return None, "Missing user_id."
    if not isinstance(quote, dict):
        return None, "Quote is invalid. Pick an amount again."
    try:
        raw_cny = quote["amount_cny"]
        raw_usd = quote["amount_usd"]
        raw_quoted_at = quote["quoted_at"]
        raw_rate = quote["usd_cny_rate"]
        if any(
            isinstance(v, bool) or v is None
            for v in (raw_cny, raw_usd, raw_quoted_at, raw_rate)
        ):
            raise TypeError("boolean or missing quote field")
        amount_cny = Decimal(str(raw_cny))
        amount_usd, err = validate_topup_amount(raw_usd)
        rate = Decimal(str(raw_rate))
        if isinstance(raw_quoted_at, float) and not math.isfinite(raw_quoted_at):
            raise ValueError("non-finite quoted_at")
        quoted_at = int(raw_quoted_at)
        if err:
            return None, err
        if (
            not amount_cny.is_finite()
            or amount_cny <= 0
            or amount_cny != amount_cny.quantize(Decimal("0.01"))
            or not rate.is_finite()
            or not (_RATE_MIN <= rate <= _RATE_MAX)
        ):
            return None, "Quote is invalid. Pick an amount again."
        expected_cny = (amount_usd * rate).quantize(Decimal("0.01"), rounding=ROUND_CEILING)
        if amount_cny != expected_cny:
            return None, "Quote is invalid. Pick an amount again."
        now_ts = int(time.time())
        if now_ts - quoted_at > QUOTE_TTL_SECONDS:
            return None, "That price has expired. Pick an amount again for a fresh price."
        if quoted_at - now_ts > 60:
            return None, "Quote is invalid. Pick an amount again."
        amount_fen = int((expected_cny * 100).to_integral_exact())
    except (KeyError, TypeError, ValueError, InvalidOperation, OverflowError):
        return None, "Quote is invalid. Pick an amount again."
    if amount_fen <= 0:
        return None, "Quote is invalid. Pick an amount again."
    stripe = _stripe_client()
    if stripe is None:
        return None, "Stripe is not configured."
    try:
        intent = stripe.PaymentIntent.create(
            amount=amount_fen,
            currency="cny",
            payment_method_types=[channel],
            payment_method_data={"type": channel},
            confirm=True,
            description="Ranomics Tools wallet top-up",
            metadata={
                "user_id": user_id,
                "kind": "topup",
                "channel": channel,
                "amount_usd": str(amount_usd),
                "amount_cny": str(expected_cny),
                "usd_cny_rate": str(rate),
                "rate_date": str(quote.get("rate_date") or ""),
            },
            **params,
        )
    except Exception as exc:
        logger.error(
            "%s PaymentIntent.create failed user=%s usd=%s cny=%s: %s",
            channel, user_id, amount_usd, amount_cny, exc, exc_info=True,
        )
        return None, f"Could not start the {label} payment. Try again."
    pi = as_dict(intent)
    # Our own record of the quote the visitor accepted, next to the PI id.
    logger.info(
        "%s top-up PI created id=%s user=%s usd=%s cny=%s rate=%s rate_date=%s",
        channel, pi.get("id"), user_id, amount_usd, amount_cny,
        quote.get("usd_cny_rate"), quote.get("rate_date"),
    )
    return pi, None


def retrieve_own_payment_intent(
    pi_id: str, user_id: str, channel: str = CHANNEL
) -> Optional[dict]:
    """Fetch a ``channel`` top-up PI, or ``None`` unless it belongs to ``user_id``."""
    if not pi_id or not user_id:
        return None
    stripe = _stripe_client()
    if stripe is None:
        return None
    try:
        pi = as_dict(stripe.PaymentIntent.retrieve(pi_id))
    except Exception:
        logger.warning("%s PaymentIntent.retrieve failed for %s", channel, pi_id, exc_info=True)
        return None
    meta = pi.get("metadata") or {}
    if meta.get("user_id") != user_id or meta.get("channel") != channel:
        logger.warning("%s PI %s does not belong to user %s", channel, pi_id, user_id)
        return None
    return pi


def qr_payload(pi: dict) -> Optional[str]:
    """The string to encode in the QR. Stripe's hosted image URLs are never used."""
    action = pi.get("next_action") or {}
    data = (action.get("wechat_pay_display_qr_code") or {}).get("data")
    return data if isinstance(data, str) and data else None

# ponytail: user-agent sniff; an iPad asking for the desktop site reads as a computer and sees the plain QR page.
_PHONE_UA = re.compile(r"Mobi|Android|iPhone|iPad", re.IGNORECASE)


def is_phone_browser(user_agent: Optional[str]) -> bool:
    """True when the User-Agent looks like a phone or a tablet."""
    return bool(_PHONE_UA.search(user_agent or ""))


def qr_svg_data_uri(payload: str) -> str:
    """Render ``payload`` as an inline SVG data URI (no network fetch by the browser)."""
    import segno  # noqa: PLC0415

    return segno.make(payload, error="m").svg_data_uri(scale=6, border=2)


def payment_state(pi: Optional[dict]) -> str:
    """Collapse a PI status to ``pending``, ``succeeded`` or ``failed``."""
    status = (pi or {}).get("status")
    if status == "succeeded":
        return "succeeded"
    if status in ("requires_action", "processing"):
        return "pending"
    # requires_payment_method after a confirmed WeChat attempt means the
    # visitor declined or the 2-hour QR window lapsed; canceled is final.
    return "failed"
