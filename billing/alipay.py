"""Alipay wallet top-ups, charged in yuan, credited in US dollars.

Same quote, PaymentIntent and webhook credit path as ``billing/wechat.py``,
but the visitor pays on Alipay's page instead of scanning our QR. Stripe returns
``next_action.alipay_handle_redirect.url``, the browser is sent there, and
Stripe sends it back to ``return_url`` on our site. That first hop is a
``hooks.stripe.com`` page whose reachability from mainland China is untested;
the routes 404 unless ``ALIPAY_ENABLED`` is set (``shared/feature_flags.py``).
"""

from __future__ import annotations

from typing import Optional, Tuple

from billing.checkout import _base_url
from billing.wechat import create_cny_payment_intent

CHANNEL = "alipay"
RETURN_PATH = "/account/wallet/alipay"


def create_alipay_payment_intent(
    user_id: str, quote: dict
) -> Tuple[Optional[dict], Optional[str]]:
    """Create and confirm a CNY Alipay PaymentIntent that returns to ``RETURN_PATH``."""
    return create_cny_payment_intent(
        user_id, quote, CHANNEL, return_url=_base_url() + RETURN_PATH
    )


def redirect_url(pi: Optional[dict]) -> Optional[str]:
    """The https URL Stripe gave for the Alipay redirect, or ``None``."""
    action = (pi or {}).get("next_action") or {}
    url = (action.get("alipay_handle_redirect") or {}).get("url")
    return url if isinstance(url, str) and url.startswith("https://") else None
