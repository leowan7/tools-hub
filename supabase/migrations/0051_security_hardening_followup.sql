-- 0051_security_hardening_followup.sql
--
-- Follow-up hardening surfaced by independent second-agent review of 0050:
--   1. credit_wallet: normalize blank stripe_event_id / stripe_payment_intent_id
--      to NULL and ONLY swallow unique_violation on wallet_transactions_stripe_event_id_key
--      (re-raise any other constraint violation so a payment_intent collision
--      can never silently skip crediting).
--   2. Reject PostgreSQL 'NaN'::numeric and ±'Infinity'::numeric in
--      credit_wallet, try_hold_for_job, and settle_hold (in Postgres,
--      'NaN'::numeric <= 0 evaluates to FALSE).
--   3. Lock down public.lab_campaigns.notes_internal via column-level SELECT
--      for authenticated (omitting notes_internal).
--   4. Revoke PUBLIC / anon / authenticated SELECT on all 8 public.* reporting
--      views and set security_invoker = true on the 6 views that were running
--      with definer privileges (bypassing RLS).

CREATE OR REPLACE FUNCTION public.credit_wallet(
    p_user_id                  uuid,
    p_amount_usd               numeric,
    p_kind                     text,
    p_stripe_event_id          text DEFAULT NULL,
    p_stripe_payment_intent_id text DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_kind       public.wallet_tx_kind;
    v_amount     numeric;
    v_balance    numeric;
    v_tx_id      bigint;
    v_existing   bigint;
    v_event_id   text;
    v_pi_id      text;
    v_constraint text;
BEGIN
    IF p_amount_usd IS NULL
       OR p_amount_usd = 'NaN'::numeric
       OR p_amount_usd = 'Infinity'::numeric
       OR p_amount_usd = '-Infinity'::numeric
       OR p_amount_usd <= 0 THEN
        RAISE EXCEPTION 'credit_wallet: p_amount_usd must be finite and positive, got %', p_amount_usd
            USING ERRCODE = '22023';
    END IF;
    v_amount := round(p_amount_usd, 4);
    IF v_amount <= 0 THEN
        RAISE EXCEPTION 'credit_wallet: rounded p_amount_usd must be positive, got %', p_amount_usd
            USING ERRCODE = '22023';
    END IF;

    v_kind := p_kind::public.wallet_tx_kind;
    IF v_kind NOT IN (
        'signup_credit'::public.wallet_tx_kind,
        'topup'::public.wallet_tx_kind,
        'auto_reload'::public.wallet_tx_kind,
        'promo'::public.wallet_tx_kind,
        'adjustment'::public.wallet_tx_kind,
        'hold_release'::public.wallet_tx_kind
    ) THEN
        RAISE EXCEPTION 'credit_wallet: kind % is not a credit kind', v_kind
            USING ERRCODE = '22023';
    END IF;

    v_event_id := NULLIF(BTRIM(p_stripe_event_id), '');
    v_pi_id := NULLIF(BTRIM(p_stripe_payment_intent_id), '');

    INSERT INTO public.user_wallets (user_id, balance_usd)
    VALUES (p_user_id, 0)
    ON CONFLICT (user_id) DO NOTHING;

    PERFORM 1 FROM public.user_wallets WHERE user_id = p_user_id FOR UPDATE;

    IF v_event_id IS NOT NULL THEN
        SELECT id INTO v_existing
          FROM public.wallet_transactions
         WHERE stripe_event_id = v_event_id;
        IF v_existing IS NOT NULL THEN
            RETURN NULL;
        END IF;
    END IF;

    SELECT COALESCE(SUM(amount_usd), 0) INTO v_balance
      FROM public.wallet_transactions
     WHERE user_id = p_user_id;

    BEGIN
        INSERT INTO public.wallet_transactions
            (user_id, kind, amount_usd, balance_after_usd,
             stripe_event_id, stripe_payment_intent_id)
        VALUES
            (p_user_id, v_kind, v_amount, v_balance + v_amount,
             v_event_id, v_pi_id)
        RETURNING id INTO v_tx_id;
    EXCEPTION WHEN unique_violation THEN
        GET STACKED DIAGNOSTICS v_constraint = CONSTRAINT_NAME;
        IF v_constraint = 'wallet_transactions_stripe_event_id_key' THEN
            RETURN NULL;
        END IF;
        RAISE;
    END;

    UPDATE public.user_wallets
       SET balance_usd = v_balance + v_amount
     WHERE user_id = p_user_id;

    RETURN v_tx_id;
END $$;

CREATE OR REPLACE FUNCTION public.try_hold_for_job(
    p_user_id      uuid,
    p_amount_usd   numeric,
    p_tool_slug    text,
    p_job_id       bigint,
    p_hard_cap_usd numeric DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_amount  numeric;
    v_balance numeric;
    v_tx_id   bigint;
    v_frozen  boolean;
BEGIN
    IF p_amount_usd IS NULL
       OR p_amount_usd = 'NaN'::numeric
       OR p_amount_usd = 'Infinity'::numeric
       OR p_amount_usd = '-Infinity'::numeric
       OR p_amount_usd <= 0 THEN
        RAISE EXCEPTION 'try_hold_for_job: p_amount_usd must be finite and positive, got %', p_amount_usd
            USING ERRCODE = '22023';
    END IF;
    IF p_hard_cap_usd IS NOT NULL AND (
        p_hard_cap_usd = 'NaN'::numeric
        OR p_hard_cap_usd = 'Infinity'::numeric
        OR p_hard_cap_usd = '-Infinity'::numeric
    ) THEN
        RAISE EXCEPTION 'try_hold_for_job: p_hard_cap_usd must be finite, got %', p_hard_cap_usd
            USING ERRCODE = '22023';
    END IF;
    v_amount := round(p_amount_usd, 4);
    IF v_amount <= 0 THEN
        RAISE EXCEPTION 'try_hold_for_job: rounded p_amount_usd must be positive, got %', p_amount_usd
            USING ERRCODE = '22023';
    END IF;

    IF p_hard_cap_usd IS NOT NULL AND (p_hard_cap_usd < 0 OR v_amount > round(p_hard_cap_usd, 4)) THEN
        RETURN NULL;
    END IF;

    SELECT wallet_frozen
      INTO v_frozen
      FROM public.user_wallets
     WHERE user_id = p_user_id
       FOR UPDATE;

    IF NOT FOUND OR v_frozen THEN
        RETURN NULL;
    END IF;

    SELECT COALESCE(SUM(amount_usd), 0) INTO v_balance
      FROM public.wallet_transactions
     WHERE user_id = p_user_id;

    IF v_balance < v_amount THEN
        RETURN NULL;
    END IF;

    INSERT INTO public.wallet_transactions
        (user_id, kind, amount_usd, balance_after_usd,
         tool_slug, job_id, estimated_cost_usd)
    VALUES
        (p_user_id, 'hold', -v_amount, v_balance - v_amount,
         p_tool_slug, p_job_id, v_amount)
    RETURNING id INTO v_tx_id;

    UPDATE public.user_wallets
       SET balance_usd = v_balance - v_amount
     WHERE user_id = p_user_id;

    RETURN v_tx_id;
END $$;

CREATE OR REPLACE FUNCTION public.settle_hold(
    p_hold_tx_id     bigint,
    p_actual_usd     numeric,
    p_hard_cap_usd   numeric,
    p_gpu_seconds    numeric,
    p_gpu_class      text,
    p_failure_reason text DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_user_id       uuid;
    v_estimate      numeric;
    v_hold_amount   numeric;
    v_hold_kind     public.wallet_tx_kind;
    v_capped_actual numeric;
    v_balance       numeric;
    v_charge_tx_id  bigint;
    v_diff          numeric;
    v_overrun       numeric;
    v_charge        numeric;
    v_absorbed      numeric;
BEGIN
    IF p_actual_usd IS NULL
       OR p_actual_usd = 'NaN'::numeric
       OR p_actual_usd = 'Infinity'::numeric
       OR p_actual_usd = '-Infinity'::numeric
       OR p_actual_usd < 0 THEN
        RAISE EXCEPTION 'settle_hold: p_actual_usd must be finite and >= 0, got %', p_actual_usd
            USING ERRCODE = '22023';
    END IF;
    IF p_hard_cap_usd IS NULL
       OR p_hard_cap_usd = 'NaN'::numeric
       OR p_hard_cap_usd = 'Infinity'::numeric
       OR p_hard_cap_usd = '-Infinity'::numeric
       OR p_hard_cap_usd < 0 THEN
        RAISE EXCEPTION 'settle_hold: p_hard_cap_usd must be finite and >= 0, got %', p_hard_cap_usd
            USING ERRCODE = '22023';
    END IF;

    SELECT user_id, estimated_cost_usd, amount_usd, kind
      INTO v_user_id, v_estimate, v_hold_amount, v_hold_kind
      FROM public.wallet_transactions
     WHERE id = p_hold_tx_id;

    IF v_user_id IS NULL THEN
        RETURN NULL;
    END IF;

    IF v_hold_kind <> 'hold'::public.wallet_tx_kind THEN
        RAISE EXCEPTION 'settle_hold: tx % is not a hold (kind=%)', p_hold_tx_id, v_hold_kind
            USING ERRCODE = '22023';
    END IF;

    PERFORM 1 FROM public.user_wallets WHERE user_id = v_user_id FOR UPDATE;

    IF EXISTS (
        SELECT 1
          FROM public.wallet_transactions
         WHERE parent_tx_id = p_hold_tx_id
    ) THEN
        RETURN NULL;
    END IF;

    v_capped_actual := round(LEAST(p_actual_usd, p_hard_cap_usd), 4);
    v_diff := round(COALESCE(v_estimate, ABS(v_hold_amount)) - v_capped_actual, 4);

    SELECT COALESCE(SUM(amount_usd), 0) INTO v_balance
      FROM public.wallet_transactions
     WHERE user_id = v_user_id;

    IF v_diff > 0 THEN
        INSERT INTO public.wallet_transactions
            (user_id, kind, amount_usd, balance_after_usd,
             tool_slug, job_id, gpu_seconds, gpu_class,
             parent_tx_id, failure_reason, notes)
        SELECT v_user_id, 'hold_release', v_diff, v_balance + v_diff,
               tool_slug, job_id, p_gpu_seconds, p_gpu_class,
               p_hold_tx_id, p_failure_reason, 'true-up surplus released'
          FROM public.wallet_transactions
         WHERE id = p_hold_tx_id
        RETURNING id INTO v_charge_tx_id;

        UPDATE public.user_wallets
           SET balance_usd = v_balance + v_diff
         WHERE user_id = v_user_id;

    ELSIF v_diff < 0 THEN
        v_overrun := ABS(v_diff);
        v_charge := GREATEST(LEAST(v_overrun, v_balance), 0);
        v_absorbed := v_overrun - v_charge;

        IF v_charge > 0 THEN
            INSERT INTO public.wallet_transactions
                (user_id, kind, amount_usd, balance_after_usd,
                 tool_slug, job_id, gpu_seconds, gpu_class,
                 parent_tx_id, failure_reason, notes)
            SELECT v_user_id, 'charge', -v_charge, v_balance - v_charge,
                   tool_slug, job_id, p_gpu_seconds, p_gpu_class,
                   p_hold_tx_id, p_failure_reason, 'true-up variance debit'
              FROM public.wallet_transactions
             WHERE id = p_hold_tx_id
            RETURNING id INTO v_charge_tx_id;

            v_balance := v_balance - v_charge;
            UPDATE public.user_wallets
               SET balance_usd = v_balance
             WHERE user_id = v_user_id;
        END IF;

        IF v_absorbed > 0 THEN
            INSERT INTO public.wallet_transactions
                (user_id, kind, amount_usd, balance_after_usd,
                 tool_slug, job_id, gpu_seconds, gpu_class,
                 estimated_cost_usd, parent_tx_id, failure_reason, notes)
            SELECT v_user_id, 'absorbed_variance', 0, v_balance,
                   tool_slug, job_id, p_gpu_seconds, p_gpu_class,
                   v_absorbed, p_hold_tx_id, p_failure_reason,
                   'overrun absorbed by Ranomics (shortfall ' || v_absorbed::text || ' USD)'
              FROM public.wallet_transactions
             WHERE id = p_hold_tx_id
            RETURNING id INTO v_charge_tx_id;
        END IF;

    ELSE
        INSERT INTO public.wallet_transactions
            (user_id, kind, amount_usd, balance_after_usd,
             tool_slug, job_id, gpu_seconds, gpu_class,
             parent_tx_id, failure_reason, notes)
        SELECT v_user_id, 'charge', 0, v_balance,
               tool_slug, job_id, p_gpu_seconds, p_gpu_class,
               p_hold_tx_id, p_failure_reason,
               CASE WHEN p_actual_usd > p_hard_cap_usd
                    THEN 'charge clamped at the tool hard cap of ' ||
                         p_hard_cap_usd::text || ' USD; metered ' ||
                         p_actual_usd::text || ' USD'
                    ELSE 'estimate matched actual' END
          FROM public.wallet_transactions
         WHERE id = p_hold_tx_id
        RETURNING id INTO v_charge_tx_id;
    END IF;

    RETURN v_charge_tx_id;
END $$;

REVOKE ALL ON FUNCTION public.credit_wallet(uuid, numeric, text, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.credit_wallet(uuid, numeric, text, text, text) TO service_role;

REVOKE ALL ON FUNCTION public.try_hold_for_job(uuid, numeric, text, bigint, numeric) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.try_hold_for_job(uuid, numeric, text, bigint, numeric) TO service_role;

REVOKE ALL ON FUNCTION public.settle_hold(bigint, numeric, numeric, numeric, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.settle_hold(bigint, numeric, numeric, numeric, text, text) TO service_role;

-- Column-level SELECT on lab_campaigns omitting notes_internal
REVOKE ALL ON TABLE public.lab_campaigns FROM PUBLIC, anon, authenticated;
GRANT SELECT (
    id, user_id, source_job_id, candidate_indices, target_name, target_context,
    assay_type, affinity_goal_kd_nm, timeline_weeks, budget_band, status,
    ranomics_contact, created_at, reviewed_at, name, webhook_url,
    idempotency_key, sequences, library_design, submission_source,
    results_status, last_transition_at, status_log, quote_total_usd,
    quote_currency, quote_line_items, quote_valid_until, quote_notes,
    results, notes_customer, source_campaign_id, candidate_refs,
    source_target_id
) ON TABLE public.lab_campaigns TO authenticated;

-- Lock down all 8 public reporting views (revoke anon/authenticated + enable security_invoker)
REVOKE ALL ON TABLE public.wallet_auto_reload_24h FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.wallet_auto_reload_month FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.wallet_30d_spend FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.tool_jobs_p90 FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.workspaces_active FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.workspaces_history FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.credits_balance FROM PUBLIC, anon, authenticated;
REVOKE ALL ON TABLE public.scout_run_count_30d FROM PUBLIC, anon, authenticated;

GRANT SELECT ON TABLE public.wallet_auto_reload_24h TO service_role;
GRANT SELECT ON TABLE public.wallet_auto_reload_month TO service_role;
GRANT SELECT ON TABLE public.wallet_30d_spend TO service_role;
GRANT SELECT ON TABLE public.tool_jobs_p90 TO service_role;
GRANT SELECT ON TABLE public.workspaces_active TO service_role;
GRANT SELECT ON TABLE public.workspaces_history TO service_role;
GRANT SELECT ON TABLE public.credits_balance TO service_role;
GRANT SELECT ON TABLE public.scout_run_count_30d TO service_role;

ALTER VIEW public.wallet_auto_reload_24h SET (security_invoker = true);
ALTER VIEW public.wallet_auto_reload_month SET (security_invoker = true);
ALTER VIEW public.wallet_30d_spend SET (security_invoker = true);
ALTER VIEW public.tool_jobs_p90 SET (security_invoker = true);
ALTER VIEW public.workspaces_active SET (security_invoker = true);
ALTER VIEW public.workspaces_history SET (security_invoker = true);
