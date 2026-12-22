"""Wallet + billing routes (blueprint refactor, Commit 7b -- MONEY PATH).

Stripe checkout / portal, the retired workspaces stubs, the wallet balance
and estimate APIs, top-up + topup-complete, the ledger view, and
auto-reload config. Lifted verbatim from ``create_app()``; the hold /
settle and Stripe logic is unchanged. Only ``@flask_app.route`` ->
``@wallet_bp.route`` and self-refs -> ``wallet.*``. The two module-level
ledger helpers move in with the routes.
"""

from __future__ import annotations

import json
import logging
import os
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

from flask import (
    Blueprint,
    abort,
    jsonify,
    redirect,
    render_template,
    request,
    session,
    url_for,
)

from shared.auth import login_required
from shared.credits import load_user_context
from shared.wallet import (
    MIN_AUTO_RELOAD_USD,
    MIN_TOPUP_USD,
    SELF_SERVE_CEILING_USD,
    _round_up_topup_amount,
    get_or_create_wallet,
)
from shared.wallet_estimates import (
    compute_hard_cap,
    cushioned_hold_usd,
    estimated_cost_for_tool,
    TOOL_SPECS,
)
from shared.wallet_guard import live_charging_enabled, live_start_usd

logger = logging.getLogger(__name__)

wallet_bp = Blueprint("wallet", __name__)


def _build_tx_lineage_annotations(client, user_id, page_rows):  # noqa: ANN001
    """Compute per-row lineage annotations for the ledger view.

    Presentation only. This reads the ledger; it never writes, never
    changes an amount or a balance, and never touches the
    SUM(amount_usd) invariant. It returns a dict keyed by transaction
    id whose values tell the template how to render each row so a hold
    plus its later settlement read as one true cost, not two charges.

    For every hold referenced by the current page (a hold row on the
    page, or the parent of a settle row on the page) we fetch the whole
    lineage (the hold plus every row whose parent_tx_id is that hold)
    even when the hold and its settlement fall on different pages, and
    compute the group net = negative of the actual compute cost.

    Annotation shape per row id:
        role      one of 'hold', 'release', 'settlement', and for a live run
                  (a $0 hold anchor, supabase/migrations/0045_live_run_debits.sql)
                  'run' on the anchor and 'debit' on each run_debit child
        settled   True when the hold has at least one child that is not a
                  run_debit
        taken     on a run, what its run_debit children took (positive),
                  summed from each debit rounded as the page prints it,
                  except where every debit is under half a cent
                  (see ``_debits_total``)
        debits    on a run, its run_debit children, oldest first
        reserved  the amount the hold reserved (positive), for holds
        outcome   for holds, what settling did with the reservation, read
                  from the children's amounts: 'more_charged' (a negative
                  charge child), 'all_returned' (releases cover the hold),
                  'part_returned' (some released) or 'none_returned'
        net       group net = SUM(amount_usd) over the lineage, from the
                  exact amounts, on the settlement row (the charge, or the
                  release when there is no charge); this is negative of the
                  actual cost, and the template branches on whether it is
                  zero, which a rounded sum cannot answer

    On any failure the function returns an empty dict so the template
    falls back to plain rendering and the ledger page never 500s.
    """
    annotations: dict = {}
    if client is None or not page_rows:
        return annotations
    try:
        # Collect the hold ids this page touches: ids of hold rows on the
        # page, plus parents of any settle rows on the page.
        hold_ids: set = set()
        for row in page_rows:
            if row.get("kind") == "hold" and row.get("id") is not None:
                hold_ids.add(row.get("id"))
            parent = row.get("parent_tx_id")
            if parent is not None:
                hold_ids.add(parent)
        if not hold_ids:
            return annotations

        hold_id_list = list(hold_ids)
        # Full lineage: the hold rows themselves plus their children,
        # scoped to this user. Two cheap queries keep the OR simple and
        # avoid depending on a specific PostgREST or_ filter syntax.
        lineage: dict = {}

        def _absorb(resp):  # noqa: ANN001
            for r in list(getattr(resp, "data", None) or []):
                rid = r.get("id")
                if rid is not None:
                    lineage[rid] = r

        holds_resp = (
            client.table("wallet_transactions")
            .select("*")
            .eq("user_id", user_id)
            .in_("id", hold_id_list)
            .execute()
        )
        _absorb(holds_resp)
        children_resp = (
            client.table("wallet_transactions")
            .select("*")
            .eq("user_id", user_id)
            .in_("parent_tx_id", hold_id_list)
            .execute()
        )
        _absorb(children_resp)

        # Group rows by their hold id (a hold groups on its own id; a
        # child groups on parent_tx_id).
        groups: dict = {hid: {"hold": None, "children": []} for hid in hold_ids}
        for r in lineage.values():
            rid = r.get("id")
            parent = r.get("parent_tx_id")
            if r.get("kind") == "hold" and rid in groups:
                groups[rid]["hold"] = r
            elif parent in groups:
                groups[parent]["children"].append(r)

        for hid, grp in groups.items():
            hold_row = grp["hold"]
            debits = sorted(
                (c for c in grp["children"] if c.get("kind") == "run_debit"),
                key=lambda c: (str(c.get("created_at") or ""), str(c.get("id"))),
            )
            children = [c for c in grp["children"] if c.get("kind") != "run_debit"]
            settled = len(children) > 0

            # Group net = SUM(amount_usd) over the hold and all children,
            # from the EXACT amounts. The template asks it a categorical
            # question -- net == 0 picks "all of it was returned when it
            # closed" over "it closed at $X"
            # (templates/wallet/transactions.html, the is_run branch) -- and
            # a per-row rounded sum answers that question wrongly in both
            # directions: thirteen debits of -1.1551 against a full release
            # print to -0.06 on a run that cost nothing, and thirteen of
            # -1.1549 against a release that kept 5 cents print to +0.01,
            # which reads as a full refund. Only ``taken`` below, which
            # stands over the debit rows themselves, is summed as printed.
            net = Decimal("0")
            have_net = False
            if hold_row is not None:
                net += _tx_amount_decimal(hold_row.get("amount_usd"))
                have_net = True
            for c in children + debits:
                net += _tx_amount_decimal(c.get("amount_usd"))
                have_net = True

            reserved = None
            if hold_row is not None:
                reserved = abs(_tx_amount_decimal(hold_row.get("amount_usd")))

            # From the amounts, never the stored notes. Rows settled before
            # supabase/migrations/0048_settle_hold_clamp_note.sql carry
            # "estimate matched actual" on the zero-amount charge of a
            # clamped settlement whose hold equalled the cap, because the
            # 0020 definition took its v_diff = 0 branch there
            # (supabase/migrations/0020_wallet_corrections.sql:263); 0048
            # changes the note it writes from then on, not the rows already
            # written.
            returned = sum(
                (_tx_amount_decimal(c.get("amount_usd")) for c in children
                 if c.get("kind") == "hold_release"),
                Decimal("0"),
            )
            if any(c.get("kind") == "charge"
                   and _tx_amount_decimal(c.get("amount_usd")) < 0
                   for c in children):
                outcome = "more_charged"
            elif reserved and returned >= reserved:
                outcome = "all_returned"
            elif returned > 0:
                outcome = "part_returned"
            else:
                outcome = "none_returned"

            for d in debits:
                if d.get("id") is not None:
                    annotations[d["id"]] = {"role": "debit"}

            # Annotate the hold row.
            if hold_row is not None and hold_row.get("id") is not None and (
                debits or reserved == 0
            ):
                annotations[hold_row["id"]] = {
                    "role": "run",
                    "settled": settled,
                    "taken": _debits_total(debits),
                    "net": net,
                    "debits": debits,
                }
            elif hold_row is not None and hold_row.get("id") is not None:
                annotations[hold_row["id"]] = {
                    "role": "hold",
                    "settled": settled,
                    "reserved": reserved,
                    "outcome": outcome,
                }

            # Pick the settlement row that carries the net label: prefer
            # the charge / absorbed_variance row; otherwise the release.
            settlement_row = None
            for c in children:
                if c.get("kind") in ("charge", "absorbed_variance"):
                    settlement_row = c
                    break
            if settlement_row is None:
                for c in children:
                    if c.get("kind") == "hold_release":
                        settlement_row = c
                        break

            for c in children:
                cid = c.get("id")
                if cid is None:
                    continue
                if c is settlement_row and have_net:
                    annotations[cid] = {"role": "settlement", "net": net}
                elif c.get("kind") == "hold_release":
                    annotations[cid] = {"role": "release"}
                else:
                    annotations[cid] = {"role": "settlement", "net": net}
    except Exception:  # noqa: BLE001
        logger.warning(
            "wallet_transactions: lineage annotation failed for %s",
            user_id, exc_info=True,
        )
        return {}
    return annotations


def _as_printed(value) -> Decimal:  # noqa: ANN001
    """A ledger amount rounded to the 2dp the page will print for that row.

    A total that stands over rows the reader can see has to be summed from
    the rows AS PRINTED, not from the exact amounts: every amount cell goes
    through ``display_record_usd``, which rounds half-up to 2dp
    (``shared/compute_campaigns.py``, ``display_record_usd``), so a total
    taken from the exact sum prints cents away from the column beneath it.
    Thirteen debits of $1.1549 print $14.95 under an exact roll-up of
    $15.01 -- pinned by
    ``tests/test_wallet_templates.py::TestRunRollUp::test_roll_up_adds_up_to_the_debit_rows_printed_under_it``.

    Only ``taken`` is summed this way. It is the one figure on this page
    that stands over the very rows it adds up -- the debit list in the
    is_run branch of ``templates/wallet/transactions.html`` -- and it adds
    rows of one sign, so rounding them cannot cross zero. ``net`` stays
    exact because the template asks it whether it IS zero.

    Sub-cent amounts are the one place the printed row and this figure
    part: ``display_record_usd`` prints a non-zero amount under half a cent
    as "<$0.01" (``shared/compute_campaigns.py``, ``display_record_usd``)
    while this contributes 0.00 for it. The template guards the is_run
    branch on ``ann.debits`` rather than on this sum being positive, so a
    run of debits under half a cent is still read as having been charged,
    and ``_debits_total`` below keeps the live "so far" figure sub-cent
    rather than rounding it to "$0.00".

    Summing what is printed is the rule ``display_total_usd`` applies for
    the launch consent panel. That helper is not reused here because it
    parses each row with ``Decimal(str(display))``
    (``shared/compute_campaigns.py``, ``display_total_usd``), which takes a
    bare 2dp numeral and not the "$1.15" / "<$0.01" strings this page's
    cells are.
    """
    return _tx_amount_decimal(value).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)


def _debits_total(debits) -> Decimal:  # noqa: ANN001
    """What a run has taken so far, as a positive amount, for the figure that
    sits directly above the debit rows themselves.

    The sum of those rows AS PRINTED (``_as_printed``), so the figure agrees
    with the column beneath it.

    One shape needs the exact sum instead: when every debit is under half a
    cent the printed sum is 0.00, which renders "$0.00", while each row renders
    "<$0.01" -- so the anchor would read as free over rows that say
    otherwise. ``display_record_usd`` renders any non-zero amount under half
    a cent as "<$0.01" (``shared/compute_campaigns.py``,
    ``display_record_usd``), so handing it the exact sum in that case prints
    the same thing the rows do.

    That shape is reachable on a nearly empty wallet: a heartbeat owes at
    least ``MIN_CHARGE_USD`` = $0.05 (``shared/wallet_estimates.py``,
    ``apply_min_charge``, reached through ``shared/wallet.py``'s
    ``compute_charge_usd`` and ``live_due_usd``), but
    ``supabase/migrations/0045_live_run_debits.sql`` debits
    ``GREATEST(LEAST(v_step, v_balance), 0)`` -- what the balance covers --
    and ``open_live_run`` in that same file admits any balance above 0.
    Pinned by ``tests/test_wallet_templates.py::TestRunRollUp::
    test_a_live_run_of_only_sub_cent_debits_does_not_read_as_free``.
    """
    printed = -sum((_as_printed(d.get("amount_usd")) for d in debits), Decimal("0"))
    if printed != 0:
        return printed
    return -sum((_tx_amount_decimal(d.get("amount_usd")) for d in debits), Decimal("0"))


def _tx_amount_decimal(value) -> Decimal:  # noqa: ANN001
    """Coerce a ledger amount to Decimal; 0 on any bad value."""
    if value is None:
        return Decimal("0")
    if isinstance(value, Decimal):
        return value
    try:
        return Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError):
        return Decimal("0")


@wallet_bp.route("/billing/checkout", methods=["GET"])
@login_required
def billing_checkout():
    """Retired: legacy per-target Workspace Stripe checkout.

    The Workspace SKU product ($499/$2,499) was retired with the
    USD-wallet pivot (the wallet is the sole money path). This route
    is kept only so bookmarked/legacy links do not 404; it redirects
    to the pricing page, which explains the wallet model.
    """
    return redirect(url_for("public.pricing"))

# ------------------------------------------------------------------
# Retired Workspace sales routes. The per-target Workspace SKU
# product ($499/$2,499) was retired with the USD-wallet pivot; the
# wallet is the sole money path. These routes are kept as redirects
# so legacy/bookmarked links do not 404.
# ------------------------------------------------------------------

@wallet_bp.route("/workspaces", methods=["GET"])
@login_required
def workspaces_list():
    """Retired: redirect to the account dashboard (wallet model)."""
    return redirect(url_for("auth.account"))

@wallet_bp.route("/workspaces/new", methods=["GET"])
@login_required
def workspaces_new():
    """Retired: redirect to pricing (wallet model, no SKU purchase)."""
    return redirect(url_for("public.pricing"))

@wallet_bp.route("/workspaces/new", methods=["POST"])
@login_required
def workspaces_new_submit():
    """Retired: the Workspace purchase flow no longer takes payment.

    Previously staged an uploaded target PDB and redirected to the
    Stripe Workspace checkout. Retired with the wallet pivot; kept as
    a redirect so a stale POST does not 500.
    """
    return redirect(url_for("public.pricing"))

@wallet_bp.route("/workspaces/<workspace_id>", methods=["GET"])
@login_required
def workspace_detail(workspace_id: str):
    """Retired: redirect to the account dashboard (wallet model)."""
    return redirect(url_for("auth.account"))

@wallet_bp.route("/billing/portal", methods=["GET"])
@login_required
def billing_portal():
    """Redirect the user to their Stripe Billing Portal session."""
    from billing.checkout import create_portal_session  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    base = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/") or request.url_root.rstrip("/")
    return_url = base + url_for("auth.account")

    # create_portal_session requires the wallet's Stripe customer id;
    # omitting it previously raised a TypeError -> hard 500 on every
    # click. Resolve it here and let the helper return a friendly
    # error (redirected below) when the wallet has no saved card.
    wallet = get_or_create_wallet(ctx.user_id) or {}
    customer_id = wallet.get("stripe_customer_id") or ""

    url, error = create_portal_session(
        customer_id=customer_id, return_url=return_url
    )
    if error or not url:
        logger.warning("Portal creation failed: %s", error)
        return redirect(url_for("auth.account") + "?portal_error=1")
    return redirect(url, code=303)

# ------------------------------------------------------------------
# Wallet endpoints
# ------------------------------------------------------------------

def _whole_count(value) -> int | None:  # noqa: ANN001
    """``value`` as an integer of 1 or more, else None."""
    if isinstance(value, str):
        try:
            value = int(value.strip())
        except ValueError:
            return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        return None
    return value


def _full_size_estimate(user_id, tool_slug: str, count: int, preset: str):  # noqa: ANN001, ANN202
    """The estimate response for a count that runs as a full-size run."""
    from shared import compute_campaigns as cc  # noqa: PLC0415
    from shared.scale_up import full_size_plan  # noqa: PLC0415

    plan = full_size_plan(tool_slug, count, preset)
    if plan is None:
        return jsonify({
            "ok": True,
            "tool_slug": tool_slug,
            "estimate_usd": None,
            "no_estimate_reason": (
                f"{count} designs cannot start as a full-size run. "
                "Reduce the count."
            ),
        })
    estimate = plan.budget_usd
    # Same top-up figure as shared/scale_up.py::quote: the start gate needs
    # the first batch, which can exceed the whole estimate.
    required = max(
        estimate, cc.first_wave_hold_usd(plan, cc.launch_concurrency_for(tool_slug))
    )
    body = {
        "ok": True,
        "tool_slug": tool_slug,
        "estimate_usd": str(estimate),
        "full_size_run": True,
        "total_subjobs": plan.total_subjobs,
        "hard_cap_usd": None,
        "scaled_hard_cap_usd": None,
        "self_serve_ceiling_usd": str(SELF_SERVE_CEILING_USD),
        "exceeds_hard_cap": False,
        "exceeds_self_serve_ceiling": False,
        "soft_block": False,
        "hard_block": False,
        "self_serve_block": False,
        "confirm_band": False,
    }
    if not user_id:
        body.update({
            "balance_usd": None,
            "balance_after_usd": None,
            "deficit_usd": "0",
            "rounded_topup_usd": "0",
            "wallet_frozen": False,
            "authenticated": False,
        })
        return jsonify(body)
    wallet = get_or_create_wallet(user_id) or {}
    balance = Decimal(str(wallet.get("balance_usd") or 0))
    deficit = max(required - balance, Decimal("0"))
    body.update({
        "balance_usd": str(balance),
        "balance_after_usd": str(balance - estimate),
        "required_usd": str(required),
        "deficit_usd": str(deficit),
        "rounded_topup_usd": str(_round_up_topup_amount(deficit)),
        "wallet_frozen": bool(wallet.get("wallet_frozen")),
    })
    return jsonify(body)


@wallet_bp.route("/api/wallet/estimate", methods=["GET"])
def api_wallet_estimate():
    """Return the wallet estimate, hard cap, and current balance.

    Used by every tool form for the inline Moment 1 display (live
    update of "Estimated cost / Balance / Balance after"). The
    endpoint is read only and idempotent; it never places a hold or
    modifies the wallet.

    Query parameters:

    * ``tool`` (or ``tool_slug``): the tool slug.
    * ``params``: optional JSON object of param values. Falls back
      to flat query params (``num_designs=100``) when omitted.

    Response shape::

        {"estimate_usd": "0.0500",
         "hard_cap_usd": "150.00",
         "balance_usd": "5.0000",
         "ok": true}

    No ``@login_required``: the tool form it feeds is public. With no
    session the estimate and cap are still returned, ``balance_usd``
    and ``balance_after_usd`` come back null, and every wallet-derived
    block flag is false.

    All money values are returned as JSON strings to preserve
    Decimal precision through JSON's float coercion.
    """
    tool_slug = (
        request.args.get("tool")
        or request.args.get("tool_slug")
        or ""
    ).strip()
    if not tool_slug:
        return jsonify({"error": "missing_tool_slug"}), 400

    user_id = session.get("user_id")
    # Resolve params: prefer a JSON ``params`` blob, fall back to
    # flat query args minus the meta keys.
    params: dict[str, object] = {}
    raw_params = request.args.get("params")
    if raw_params:
        try:
            parsed = json.loads(raw_params)
            if isinstance(parsed, dict):
                params = parsed
        except (ValueError, TypeError):
            pass
    if not params:
        for key, value in request.args.items():
            if key in {"tool", "tool_slug", "params"}:
                continue
            if not value:
                continue
            # Coerce numerics so the estimator's scaling math works.
            try:
                params[key] = int(value)
                continue
            except ValueError:
                pass
            try:
                params[key] = float(value)
                continue
            except ValueError:
                pass
            params[key] = value

    # A count the adapter would refuse (tools/rfdiffusion/__init__.py:102
    # refuses below 1) gets no price. estimate_usd null makes the panel print
    # a dash instead of the baseline figure the estimator falls back to.
    spec = TOOL_SPECS.get(tool_slug)
    count_key = spec.scaling_param if spec else None
    if count_key and count_key in params and _whole_count(params[count_key]) is None:
        return jsonify({
            "ok": True,
            "tool_slug": tool_slug,
            "estimate_usd": None,
            "no_estimate_reason": "Enter a whole number, 1 or more.",
        })

    # Over the single-container ceiling tool_submit refuses one job
    # (blueprints/tools.py::_single_container_refusal, the same helper), so
    # price the full-size run, the figure the result page's offer shows.
    from shared.scale_up import over_ceiling_count  # noqa: PLC0415
    preset = str(params.get("preset") or "pilot")
    requested = over_ceiling_count(tool_slug, params, preset)
    if requested is not None:
        return _full_size_estimate(user_id, tool_slug, requested, preset)

    try:
        estimate = estimated_cost_for_tool(user_id, tool_slug, params)
    except Exception:  # noqa: BLE001
        logger.warning(
            "api_wallet_estimate: estimate failed for tool=%s",
            tool_slug, exc_info=True,
        )
        return jsonify({"error": "estimate_failed"}), 500

    try:
        hard_cap = compute_hard_cap(tool_slug, params)
    except Exception:  # noqa: BLE001
        logger.warning(
            "api_wallet_estimate: hard cap failed for tool=%s",
            tool_slug, exc_info=True,
        )
        hard_cap = Decimal("0")

    balance = Decimal("0")
    wallet = None
    if user_id:
        wallet = get_or_create_wallet(user_id)
        balance = Decimal(str((wallet or {}).get("balance_usd") or 0))

    exceeds_self_serve = estimate > SELF_SERVE_CEILING_USD
    exceeds_hard_cap = estimate > hard_cap

    # What submit actually needs in the wallet (shared/wallet_guard.py): a
    # live-charging tool needs a balance above $0 (``open_live_run``) and at
    # least ``live_start_usd``; any
    # other paid run needs ``cushioned_hold_usd``, which reserve_hold refuses
    # a balance below. A free run reserves nothing. The deficit is measured
    # against this, so the form shows the gate for a balance that covers the
    # price but not the hold.
    required = estimate
    if (user_id and estimate > 0 and not exceeds_hard_cap and not exceeds_self_serve
            and live_charging_enabled(tool_slug, params)):
        required = live_start_usd(tool_slug, params) if balance > 0 else estimate
    elif user_id and estimate > 0 and not exceeds_hard_cap and not exceeds_self_serve:
        try:
            required = max(estimate, cushioned_hold_usd(user_id, tool_slug, params))
        except Exception:  # noqa: BLE001
            logger.warning(
                "api_wallet_estimate: hold failed for tool=%s",
                tool_slug, exc_info=True,
            )

    # Derived contract values. templates/wallet/_partials.html reads
    # deficit_usd only as the gate's show flag; no page reads rounded_topup_usd
    # (tests/test_no_prerun_numbers_logged_in.py).
    deficit = max(required - balance, Decimal("0"))
    rounded_topup = _round_up_topup_amount(deficit)
    # Soft warning band: estimate has eaten 80% of the current
    # balance without going under, so the user is close to a top up
    # gate on the next click. Suppressed when a harder block trips.
    soft_block = False
    if balance > 0 and not exceeds_hard_cap and not exceeds_self_serve:
        soft_block = estimate >= (balance * Decimal("0.8")) and (
            estimate < balance
        )
    # Hard block: the estimate is over this tool's per-job cap, which the
    # partial words as "exceeds the ceiling for a single job". A balance
    # that merely falls short has a deficit, and the partial's top-up
    # gate shows only while hard_block is false
    # (templates/wallet/_partials.html, ``insufficient``).
    hard_block = exceeds_hard_cap
    wallet_frozen = bool((wallet or {}).get("wallet_frozen"))

    # ANONYMOUS CALLER. This endpoint has never been @login_required,
    # but every balance-derived field assumed a wallet existed — with
    # no session the "balance" was 0, which made ``hard_block`` true
    # for every tool and painted "Estimate exceeds the ceiling for a
    # single job. Run this as a campaign" over the estimate panel. Now
    # that /tools/<slug> renders the real form to logged-out visitors,
    # that is a page a stranger actually sees. Report the estimate and
    # the cap, report the balance as null, and leave the wallet-derived
    # gates off; the wallet partial drops its balance rows on the same
    # signal, and the real spend gate is @login_required on submit.
    if not user_id:
        return jsonify({
            "ok": True,
            "tool_slug": tool_slug,
            "count_key": count_key,
            "estimate_usd": str(estimate),
            "hard_cap_usd": str(hard_cap),
            "balance_usd": None,
            "balance_after_usd": None,
            "self_serve_ceiling_usd": str(SELF_SERVE_CEILING_USD),
            "exceeds_hard_cap": exceeds_hard_cap,
            "exceeds_self_serve_ceiling": exceeds_self_serve,
            "deficit_usd": "0",
            "rounded_topup_usd": "0",
            "scaled_hard_cap_usd": str(hard_cap),
            "soft_block": False,
            "hard_block": False,
            "self_serve_block": exceeds_self_serve,
            "confirm_band": exceeds_hard_cap,
            "wallet_frozen": False,
            "authenticated": False,
        })

    return jsonify({
        "ok": True,
        "tool_slug": tool_slug,
        "count_key": count_key,
        "estimate_usd": str(estimate),
        "hard_cap_usd": str(hard_cap),
        "balance_usd": str(balance),
        "balance_after_usd": str(balance - estimate),
        "required_usd": str(required),
        "self_serve_ceiling_usd": str(SELF_SERVE_CEILING_USD),
        "exceeds_hard_cap": exceeds_hard_cap,
        "exceeds_self_serve_ceiling": exceeds_self_serve,
        # Wave 3 contract keys consumed by wallet/_partials.html JS.
        # Names align with the partial's documented schema.
        "deficit_usd": str(deficit),
        "rounded_topup_usd": str(rounded_topup),
        "scaled_hard_cap_usd": str(hard_cap),
        "soft_block": soft_block,
        "hard_block": hard_block,
        "self_serve_block": exceeds_self_serve,
        "confirm_band": exceeds_hard_cap,
        "wallet_frozen": wallet_frozen,
    })

@wallet_bp.route("/api/wallet/balance", methods=["GET"])
def api_wallet_balance():
    """Return the current wallet balance for the logged-in user.

    Used by the nav-chip JS to refresh after a top-up redirect or
    window-focus without forcing a full page reload. Read-only and
    idempotent. Returns 401 if no session.

    Response shape::

        {"balance_usd": "5.0000", "wallet_frozen": false}
    """
    user_id = session.get("user_id")
    if not user_id:
        return jsonify({"error": "unauthorized"}), 401
    wallet = get_or_create_wallet(user_id) or {}
    return jsonify({
        "balance_usd": str(Decimal(str(wallet.get("balance_usd") or 0))),
        "wallet_frozen": bool(wallet.get("wallet_frozen")),
    })

@wallet_bp.route("/account/topup-complete", methods=["GET"])
@login_required
def topup_complete():
    """Stripe Checkout success_url landing page.

    Validates the ``session_id`` query parameter against Stripe and
    renders a confirmation. The webhook handler in
    ``webhooks/stripe.py`` actually credits the wallet on the
    ``checkout.session.completed`` event; this route is the user
    visible confirmation while that webhook flies.

    When the gate flow stashed an original tool form, the user can
    click 'Return to <tool>' from the confirmation to land back on
    the tool form with values preserved.
    """
    from billing.checkout import retrieve_topup_session  # noqa: PLC0415

    ctx = load_user_context()
    session_id = (request.args.get("session_id") or "").strip()
    gate_payload = session.pop("wallet_gate_form", None) or {}
    return_tool = (gate_payload or {}).get("tool")

    if not session_id:
        return render_template(
            "wallet/topup.html",
            topup_error=(
                "No Stripe session was provided. If you just paid, "
                "your wallet will update shortly. Refresh the "
                "Account page to see the balance."
            ),
            wallet=get_or_create_wallet(ctx.user_id) if ctx else None,
            return_tool=return_tool,
        )

    stripe_session, err = retrieve_topup_session(session_id)
    if err or not stripe_session:
        logger.warning(
            "topup_complete: could not retrieve session=%s err=%s",
            session_id, err,
        )
        return render_template(
            "wallet/topup.html",
            topup_error=(
                "Could not validate the Stripe session. The webhook "
                "still credits the wallet when payment clears."
            ),
            wallet=get_or_create_wallet(ctx.user_id) if ctx else None,
            return_tool=return_tool,
        )

    # Owner check: the session metadata.user_id must match the
    # signed in user so a leaked session_id link does not expose
    # another user's amount or status.
    metadata = stripe_session.get("metadata") or {}
    if ctx and metadata.get("user_id") and metadata["user_id"] != ctx.user_id:
        logger.warning(
            "topup_complete: session=%s user mismatch (session=%s viewer=%s)",
            session_id, metadata.get("user_id"), ctx.user_id,
        )
        return render_template(
            "wallet/topup.html",
            topup_error=(
                "This Checkout session belongs to a different account."
            ),
            wallet=get_or_create_wallet(ctx.user_id),
            return_tool=return_tool,
        )

    wallet = get_or_create_wallet(ctx.user_id) if ctx else None
    # Pass ?topup=success on the return URL so wallet-nav.js polls the
    # balance while the Stripe webhook lands — the user can otherwise
    # see a stale chip for a few seconds after redirect.
    return render_template(
        "wallet/topup.html",
        topup_success=True,
        stripe_session=stripe_session,
        wallet=wallet,
        return_tool=return_tool,
        return_tool_url=(
            url_for("tools.tool_form", tool=return_tool) + "?topup=success"
            if return_tool else None
        ),
    )

# ------------------------------------------------------------------
# Wallet UI routes
# ------------------------------------------------------------------
#
# Five routes back the wallet self serve surface:
#
#   GET  /account/wallet                -> overview dashboard
#   GET  /account/wallet/topup          -> top up form (standalone)
#   POST /account/wallet/checkout       -> create Stripe Checkout, 302
#   GET  /account/wallet/transactions   -> paginated ledger
#   POST /account/wallet/auto-reload    -> save auto reload settings
#
# The gate flow lives on the same /account/wallet/topup template via
# the requires_wallet decorator (shared/wallet_guard.py::_render_topup_gate);
# the standalone topup form below renders the same template with no
# gate_reason.

@wallet_bp.route("/account/wallet", methods=["GET"])
@login_required
def wallet_overview():
    """Render the wallet overview dashboard.

    Shows current balance, today plus 30 day spend, auto reload
    status, the 10 most recent ledger rows, and a Binder Pilot
    callout for users averaging >$1000 / 30d.
    """
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    wallet = get_or_create_wallet(ctx.user_id) or {}

    # Decorate the wallet with derived fields the template reads.
    # _spent_today_usd is a private helper but the values it returns
    # are stable; we shape the dict here rather than pushing the
    # query into the template.
    from shared.wallet import _spent_today_usd  # noqa: PLC0415

    spent_today = _spent_today_usd(ctx.user_id)
    try:
        wallet["spent_today_usd"] = float(spent_today)
    except Exception:  # pragma: no cover (defensive)
        wallet["spent_today_usd"] = 0.0

    # 30-day spend: net of holds, releases, and charges over a
    # rolling 30-day window. Same canonical formula as the daily
    # figure (shared.wallet._net_spend_usd), just a wider cutoff.
    from datetime import datetime, timezone, timedelta  # noqa: PLC0415
    from shared.credits import get_service_client  # noqa: PLC0415
    from shared.wallet import _net_spend_usd  # noqa: PLC0415

    cutoff_30d = datetime.now(timezone.utc) - timedelta(days=30)
    spent_30d = _net_spend_usd(ctx.user_id, cutoff_30d)

    client = get_service_client()
    recent_transactions: list = []
    if client is not None:
        try:
            tx_response = (
                client.table("wallet_transactions")
                .select("*")
                .eq("user_id", ctx.user_id)
                .order("created_at", desc=True)
                .limit(10)
                .execute()
            )
            recent_transactions = list(
                getattr(tx_response, "data", None) or []
            )
        except Exception:  # noqa: BLE001
            logger.warning(
                "wallet_overview: recent ledger lookup failed for %s",
                ctx.user_id, exc_info=True,
            )

    try:
        wallet["spent_30d_usd"] = float(spent_30d)
    except Exception:  # pragma: no cover
        wallet["spent_30d_usd"] = 0.0

    return render_template(
        "wallet/overview.html",
        wallet=wallet,
        recent_transactions=recent_transactions,
        user_email=session.get("user_email", ""),
    )

@wallet_bp.route("/account/wallet/topup", methods=["GET"])
@login_required
def wallet_topup():
    """Render the standalone wallet top up form.

    The gate flow renders the same template with ``gate_reason`` and
    ``next_url`` set; this route renders it with neither, so the user can
    top up manually without coming from a tool gate. ``topup_error``
    is read from the query string so the POST handler can redirect
    here with an inline error.
    """
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    wallet = get_or_create_wallet(ctx.user_id) or {}
    if wallet.get("wallet_frozen"):
        return redirect(url_for("wallet.wallet_overview") + "?wallet_frozen=1")
    topup_error = (request.args.get("topup_error") or "").strip() or None
    # Arrived from a tool form's gate link (templates/wallet/_partials.html::
    # wallet_topup_gate): ``tool`` makes the post-checkout page offer "Return
    # to <tool>". No gate notice: this route has no estimate, so a reload
    # after a top-up cannot tell whether the balance still falls short.
    tool = (request.args.get("tool") or "").strip()
    # The adapter registry, not TOOL_SPECS: the latter still carries the
    # historic key "alphafold2" whose adapter registers as "af2"
    # (shared/wallet_estimates.py), so ?tool=alphafold2 would offer a link to
    # /tools/alphafold2, which blueprints/tools.py::_require_tool 404s.
    from shared.feature_flags import tool_enabled
    from tools import base as tool_base

    if tool_base.get(tool) is not None and tool_enabled(tool):
        session["wallet_gate_form"] = {"tool": tool}
    else:
        tool = ""
    return render_template(
        "wallet/topup.html",
        wallet=wallet,
        return_tool=tool or None,
        min_topup_usd=MIN_TOPUP_USD,
        next_url=None,
        topup_action_url="/account/wallet/checkout",
        topup_error=topup_error,
    )

@wallet_bp.route("/account/wallet/checkout", methods=["POST"])
@login_required
def wallet_checkout():
    """Create a Stripe Checkout Session for a wallet top up.

    Reads ``amount_usd`` from the form, hands off to
    :func:`billing.checkout.create_topup_session`, and redirects to
    the returned Stripe URL. Any error redirects back to
    ``/account/wallet/topup?topup_error=<msg>`` so the user lands on
    a form they can retry.
    """
    from billing.checkout import create_topup_session  # noqa: PLC0415
    from urllib.parse import quote  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    wallet = get_or_create_wallet(ctx.user_id) or {}
    if wallet.get("wallet_frozen"):
        return redirect(url_for("wallet.wallet_overview") + "?wallet_frozen=1")

    amount_raw = (request.form.get("amount_usd") or "").strip()
    if not amount_raw:
        return redirect(
            "/account/wallet/topup?topup_error="
            + quote("Pick an amount to top up.")
        )

    try:
        amount = Decimal(amount_raw)
        if not amount.is_finite():
            raise ValueError("non-finite amount")
    except (InvalidOperation, ValueError):
        return redirect(
            "/account/wallet/topup?topup_error="
            + quote("Top up amount must be a number.")
        )

    # NOTE: this used to stash request.form["next"] on the session as
    # wallet_gate_form["return_url"]. Nothing ever read that key — the only
    # reader, topup_complete(), reads gate_payload["tool"], which the
    # wallet_guard decorator sets. It was a dead write of a user-controlled
    # value into the session, so it is gone rather than validated.

    save_pm_raw = (
        request.form.get("save_payment_method") or ""
    ).strip().lower()
    save_payment_method = save_pm_raw in {"on", "true", "1", "yes"}

    existing_customer_id = (wallet.get("stripe_customer_id") or "").strip() or None
    result, err = create_topup_session(
        ctx.user_id,
        ctx.email,
        amount,
        save_payment_method=save_payment_method,
        stripe_customer_id=existing_customer_id,
    )
    if err or not result:
        return redirect(
            "/account/wallet/topup?topup_error=" + quote(err or "Checkout failed.")
        )

    return redirect(result.get("url"))


def _topup_error_redirect(message: str):
    from urllib.parse import quote  # noqa: PLC0415

    return redirect("/account/wallet/topup?topup_error=" + quote(message))


@wallet_bp.app_template_global("wechat_pay_enabled")
def _wechat_pay_enabled_global() -> bool:
    from shared.feature_flags import wechat_pay_enabled  # noqa: PLC0415

    return wechat_pay_enabled()


@wallet_bp.app_template_global("alipay_enabled")
def _alipay_enabled_global() -> bool:
    from shared.feature_flags import alipay_enabled  # noqa: PLC0415

    return alipay_enabled()


def _flag_on(flag):  # noqa: ANN001, ANN202
    """404 the wrapped route for a signed-in caller unless ``flag()`` is true."""
    from functools import wraps  # noqa: PLC0415

    def decorator(view):  # noqa: ANN001, ANN202
        @wraps(view)
        def wrapped(*args, **kwargs):  # noqa: ANN002, ANN003, ANN202
            if not flag():
                abort(404)
            return view(*args, **kwargs)

        return wrapped

    return decorator


_wechat_pay_on = _flag_on(_wechat_pay_enabled_global)
_alipay_on = _flag_on(_alipay_enabled_global)


def _yuan_quote_page(session_key: str, template: str):  # noqa: ANN202
    """Show the yuan price for a USD top-up before any payment is created.

    The quote is kept in the signed session under ``session_key`` so the
    confirm step charges exactly what this page showed.
    """
    from billing.wechat import is_phone_browser, make_quote  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    wallet = get_or_create_wallet(ctx.user_id) or {}
    if wallet.get("wallet_frozen"):
        return redirect(url_for("wallet.wallet_overview") + "?wallet_frozen=1")

    quote, err = make_quote((request.form.get("amount_usd") or "").strip())
    if err or not quote:
        return _topup_error_redirect(err or "Could not price the top up.")
    session[session_key] = quote
    return render_template(
        template, quote=quote, pi=None,
        on_phone=is_phone_browser(request.headers.get("User-Agent")),
    )


def _confirmed_yuan_quote(session_key: str):  # noqa: ANN202
    """Return ``(user_id, quote, None)`` for the quote this POST confirmed.

    Otherwise ``(None, None, response)``, and nothing may be charged.
    """
    ctx = load_user_context()
    if ctx is None:
        return None, None, redirect(url_for("auth.login"))
    wallet = get_or_create_wallet(ctx.user_id) or {}
    if wallet.get("wallet_frozen"):
        return None, None, redirect(url_for("wallet.wallet_overview") + "?wallet_frozen=1")

    quote = session.pop(session_key, None)
    if not isinstance(quote, dict):
        return None, None, _topup_error_redirect("Pick an amount to top up.")
    # The page that was confirmed must be the quote in the session (another
    # tab may have replaced it).
    if (request.form.get("amount_usd"), request.form.get("amount_cny")) != (
        quote.get("amount_usd"), quote.get("amount_cny")
    ):
        return None, None, _topup_error_redirect(
            "The price changed in another tab. Pick an amount again."
        )
    return ctx.user_id, quote, None


@wallet_bp.route("/account/wallet/wechat/quote", methods=["POST"])
@login_required
@_wechat_pay_on
def wallet_wechat_quote():
    """Show the yuan price for a WeChat Pay top-up."""
    return _yuan_quote_page("wechat_quote", "wallet/wechat.html")


@wallet_bp.route("/account/wallet/wechat", methods=["POST"])
@login_required
@_wechat_pay_on
def wallet_wechat_create():
    """Create the WeChat Pay PaymentIntent for the quote in the session."""
    from billing.wechat import create_wechat_payment_intent  # noqa: PLC0415

    user_id, quote, refused = _confirmed_yuan_quote("wechat_quote")
    if refused is not None:
        return refused
    pi, err = create_wechat_payment_intent(user_id, quote)
    if err or not pi or not pi.get("id"):
        return _topup_error_redirect(err or "Could not start the WeChat Pay payment.")
    session["wechat_pi"] = pi["id"]
    return redirect(url_for("wallet.wallet_wechat_page"))


@wallet_bp.route("/account/wallet/wechat", methods=["GET"])
@login_required
@_wechat_pay_on
def wallet_wechat_page():
    """Show the WeChat Pay QR for the caller's own pending PaymentIntent."""
    from billing.wechat import (  # noqa: PLC0415
        is_phone_browser,
        payment_state,
        qr_payload,
        qr_svg_data_uri,
        retrieve_own_payment_intent,
    )

    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    pi = retrieve_own_payment_intent(session.get("wechat_pi") or "", ctx.user_id)
    if pi is None:
        return _topup_error_redirect("No WeChat Pay payment in progress.")
    state = payment_state(pi)
    payload = qr_payload(pi) if state == "pending" else None
    return render_template(
        "wallet/wechat.html",
        quote=pi.get("metadata") or {},
        pi=pi,
        state=state,
        qr_src=qr_svg_data_uri(payload) if payload else None,
        on_phone=is_phone_browser(request.headers.get("User-Agent")),
    )


@wallet_bp.route("/account/wallet/wechat/status", methods=["GET"])
@login_required
@_wechat_pay_on
def wallet_wechat_status():
    """Read-only status of the caller's own WeChat PaymentIntent. Never credits."""
    from billing.wechat import payment_state, retrieve_own_payment_intent  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return jsonify({"status": "unknown"}), 401
    pi = retrieve_own_payment_intent(session.get("wechat_pi") or "", ctx.user_id)
    if pi is None:
        return jsonify({"status": "unknown"}), 404
    return jsonify({"status": payment_state(pi)})

@wallet_bp.route("/account/wallet/alipay/quote", methods=["POST"])
@login_required
@_alipay_on
def wallet_alipay_quote():
    """Show the yuan price for an Alipay top-up."""
    return _yuan_quote_page("alipay_quote", "wallet/alipay.html")


@wallet_bp.route("/account/wallet/alipay", methods=["POST"])
@login_required
@_alipay_on
def wallet_alipay_create():
    """Create the Alipay PaymentIntent for the quote in the session and send the browser to pay."""
    from billing.alipay import create_alipay_payment_intent, redirect_url  # noqa: PLC0415

    user_id, quote, refused = _confirmed_yuan_quote("alipay_quote")
    if refused is not None:
        return refused
    pi, err = create_alipay_payment_intent(user_id, quote)
    url = redirect_url(pi)
    if err or not pi or not pi.get("id") or not url:
        return _topup_error_redirect(err or "Could not start the Alipay payment. Try again.")
    session["alipay_pi"] = pi["id"]
    return redirect(url)


@wallet_bp.route("/account/wallet/alipay", methods=["GET"])
@login_required
@_alipay_on
def wallet_alipay_page():
    """Alipay return page for the caller's own PaymentIntent.

    The PaymentIntent comes from the session; the ``payment_intent`` query
    parameter Stripe appends is ignored. Never credits.
    """
    # Stripe appends payment_intent_client_secret; redirect it off the URL
    # before any page (and its analytics) loads.
    if request.args:
        return redirect(url_for("wallet.wallet_alipay_page"))
    from billing.alipay import CHANNEL, redirect_url  # noqa: PLC0415
    from billing.wechat import payment_state, retrieve_own_payment_intent  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))
    pi = retrieve_own_payment_intent(session.get("alipay_pi") or "", ctx.user_id, CHANNEL)
    if pi is None:
        return _topup_error_redirect("No Alipay payment in progress.")
    state = payment_state(pi)
    return render_template(
        "wallet/alipay.html",
        quote=pi.get("metadata") or {},
        pi=pi,
        state=state,
        continue_url=redirect_url(pi) if state == "pending" else None,
    )


@wallet_bp.route("/account/wallet/alipay/status", methods=["GET"])
@login_required
@_alipay_on
def wallet_alipay_status():
    """Read-only status of the caller's own Alipay PaymentIntent. Never credits."""
    from billing.alipay import CHANNEL  # noqa: PLC0415
    from billing.wechat import payment_state, retrieve_own_payment_intent  # noqa: PLC0415

    ctx = load_user_context()
    if ctx is None:
        return jsonify({"status": "unknown"}), 401
    pi = retrieve_own_payment_intent(session.get("alipay_pi") or "", ctx.user_id, CHANNEL)
    if pi is None:
        return jsonify({"status": "unknown"}), 404
    return jsonify({"status": payment_state(pi)})


@wallet_bp.route("/account/wallet/transactions", methods=["GET"])
@login_required
def wallet_transactions():
    """Render the paginated ledger view.

    ``page`` query param drives offset; 25 rows per page. ``kind``
    query param optionally filters by ledger kind (signup_credit,
    topup, charge, etc.).
    """
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    wallet = get_or_create_wallet(ctx.user_id) or {}

    try:
        page = int((request.args.get("page") or "1").strip())
    except ValueError:
        page = 1
    if page < 1:
        page = 1
    page_size = 25
    offset = (page - 1) * page_size

    filter_kind = (request.args.get("kind") or "").strip() or None

    transactions: list = []
    total_count = None
    has_next = False
    from shared.credits import get_service_client  # noqa: PLC0415

    client = get_service_client()
    if client is not None:
        try:
            query = (
                client.table("wallet_transactions")
                .select("*", count="exact")
                .eq("user_id", ctx.user_id)
            )
            if filter_kind == "charge":
                query = query.in_("kind", ["charge", "run_debit"])
            elif filter_kind:
                query = query.eq("kind", filter_kind)
            else:
                query = query.neq("kind", "run_debit")
            # Pull one extra row so we can tell whether a next page
            # exists without a second count query.
            response = (
                query.order("created_at", desc=True)
                .range(offset, offset + page_size)
                .execute()
            )
            rows = list(getattr(response, "data", None) or [])
            if len(rows) > page_size:
                has_next = True
                rows = rows[:page_size]
            transactions = rows
            total_count = getattr(response, "count", None)
        except Exception:  # noqa: BLE001
            logger.warning(
                "wallet_transactions: ledger lookup failed for %s",
                ctx.user_id, exc_info=True,
            )

    # Read-side lineage annotation. Presentation only: no amount,
    # balance, or ledger row is changed. For every hold on this page
    # (or referenced by a settle row on this page) we fetch the full
    # lineage (the hold plus every row whose parent_tx_id is the
    # hold) so the true net cost of a job can be shown even when the
    # hold and its settlement straddle a page boundary. Any failure
    # falls back to plain rendering; the ledger page must never 500
    # because of this extra query.
    tx_annotations = _build_tx_lineage_annotations(
        client, ctx.user_id, transactions,
    )

    return render_template(
        "wallet/transactions.html",
        wallet=wallet,
        transactions=transactions,
        tx_annotations=tx_annotations,
        filter_kind=filter_kind,
        page=page,
        page_size=page_size,
        has_next=has_next,
        has_prev=page > 1,
        total_count=total_count,
    )

@wallet_bp.route("/account/wallet/auto-reload", methods=["POST"])
@login_required
def wallet_auto_reload():
    """Persist auto reload settings on the ``user_wallets`` row.

    Reads ``auto_reload_enabled`` (on / off), ``threshold_usd``,
    ``amount_usd``, and ``monthly_cap_usd`` from the form. Coerces
    numeric fields and clamps them to safe ranges so a runaway form
    post cannot set a 1 cent threshold or a million dollar cap.
    """
    ctx = load_user_context()
    if ctx is None:
        return redirect(url_for("auth.login"))

    # Form fields land under the input names defined in topup.html
    # (auto_reload_enabled / _threshold_usd / _amount_usd /
    # _monthly_cap_usd). Accept both the bare and the suffixed names
    # so a future template rename does not silently break the route.
    enabled_raw = (
        request.form.get("auto_reload_enabled")
        or request.form.get("enabled")
        or ""
    ).strip().lower()
    enabled = enabled_raw in {"on", "true", "1", "yes"}

    def _coerce(name_a: str, name_b: str, default: Decimal) -> Decimal:
        raw = (
            request.form.get(name_a)
            or request.form.get(name_b)
            or ""
        ).strip()
        if not raw:
            return default
        try:
            if not Decimal(raw).is_finite():
                return default
            return Decimal(raw)
        except (InvalidOperation, ValueError):
            return default

    threshold = _coerce(
        "auto_reload_threshold_usd", "threshold_usd", Decimal("10")
    )
    amount = _coerce(
        "auto_reload_amount_usd", "amount_usd", Decimal("50")
    )
    monthly_cap = _coerce(
        "auto_reload_monthly_cap_usd", "monthly_cap_usd", Decimal("1000")
    )

    # Clamp to documented safe bounds (both floors and ceilings so a runaway
    # form post cannot set a 1 cent threshold or a million dollar cap).
    threshold = min(max(threshold, Decimal("5")), Decimal("10000"))
    amount = min(max(amount, MIN_AUTO_RELOAD_USD), Decimal("10000"))
    monthly_cap = min(max(monthly_cap, Decimal("100")), Decimal("50000"))

    from shared.credits import get_service_client  # noqa: PLC0415

    # Ensure the wallet row exists before updating its auto-reload settings.
    get_or_create_wallet(ctx.user_id)
    client = get_service_client()
    if client is not None:
        try:
            client.table("user_wallets").update(
                {
                    "auto_reload_enabled": enabled,
                    "auto_reload_threshold_usd": float(threshold),
                    "auto_reload_amount_usd": float(amount),
                    "auto_reload_monthly_cap_usd": float(monthly_cap),
                }
            ).eq("user_id", ctx.user_id).execute()
        except Exception:  # noqa: BLE001
            logger.warning(
                "wallet_auto_reload: update failed for %s",
                ctx.user_id, exc_info=True,
            )

    return redirect("/account/wallet/topup#auto-reload")
