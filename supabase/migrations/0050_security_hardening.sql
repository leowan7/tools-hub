-- 0050_security_hardening.sql
--
-- Production security hardening (2026-12-20 deep audit):
--
--   1. Revoke PUBLIC / anon / authenticated EXECUTE on the four money-moving
--      SECURITY DEFINER wallet RPCs (credit_wallet, release_hold,
--      try_hold_for_job, settle_hold). Migrations 0018/0020/0035/0048 granted
--      EXECUTE to service_role without revoking PostgreSQL's default PUBLIC
--      and Supabase's anon/authenticated EXECUTE grants.
--   2. Harden those four wallet RPCs:
--        - Lock user_wallets FOR UPDATE before idempotency checks in
--          release_hold and credit_wallet (closes double-refund & 23505 races).
--        - Reject NULL / non-positive amounts in try_hold_for_job and negative
--          amounts / non-hold rows in settle_hold.
--        - Round numeric inputs to 4dp to prevent balance_usd vs ledger drift.
--        - Debit available balance before absorbing overrun in settle_hold
--          (matching settle_live_run in 0045).
--        - Enforce partial unique indexes so a hold can have at most one
--          charge/hold_release row and at most one absorbed_variance row.
--   3. Pin SET search_path = public, pg_temp on all 11 functions that lacked
--      it (8 SECURITY DEFINER wallet RPCs + 3 helper/trigger functions).
--   4. Revoke table-level SELECT on public.tool_jobs and public.user_profiles
--      from PUBLIC/anon/authenticated and grant column-level SELECT omitting
--      secret columns (tool_jobs.job_token, user_profiles.webhook_signing_secret).
--      Migration 0028's bare column-level REVOKE was a PostgreSQL no-op while
--      table-level SELECT remained granted.
--   5. Drop overly permissive authenticated INSERT/DELETE RLS policies on
--      lab_campaigns, api_keys, and storage.objects (tool-outputs), and revoke
--      unused DML/TRUNCATE/REFERENCES/TRIGGER privileges on public tables from
--      PUBLIC/anon/authenticated (all writes execute via Flask + service_role).
--
-- Safe to re-run (idempotent).

-- ---------------------------------------------------------------------------
-- 1 & 2. Hardened wallet RPCs (with SET search_path = public, pg_temp)
-- ---------------------------------------------------------------------------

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
    v_kind     public.wallet_tx_kind;
    v_amount   numeric;
    v_balance  numeric;
    v_tx_id    bigint;
    v_existing bigint;
BEGIN
    IF p_amount_usd IS NULL OR p_amount_usd <= 0 THEN
        RAISE EXCEPTION 'credit_wallet: p_amount_usd must be positive, got %', p_amount_usd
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

    -- Ensure wallet row exists and acquire row lock BEFORE the idempotency
    -- check so concurrent Stripe webhook deliveries serialize cleanly.
    INSERT INTO public.user_wallets (user_id, balance_usd)
    VALUES (p_user_id, 0)
    ON CONFLICT (user_id) DO NOTHING;

    PERFORM 1 FROM public.user_wallets WHERE user_id = p_user_id FOR UPDATE;

    IF p_stripe_event_id IS NOT NULL THEN
        SELECT id INTO v_existing
          FROM public.wallet_transactions
         WHERE stripe_event_id = p_stripe_event_id;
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
             p_stripe_event_id, p_stripe_payment_intent_id)
        RETURNING id INTO v_tx_id;
    EXCEPTION WHEN unique_violation THEN
        -- Duplicate stripe_event_id arrived concurrently across users.
        RETURN NULL;
    END;

    UPDATE public.user_wallets
       SET balance_usd = v_balance + v_amount
     WHERE user_id = p_user_id;

    RETURN v_tx_id;
END $$;

CREATE OR REPLACE FUNCTION public.release_hold(
    p_hold_tx_id bigint,
    p_reason     text DEFAULT NULL
) RETURNS bigint
LANGUAGE plpgsql SECURITY DEFINER
SET search_path = public, pg_temp
AS $$
DECLARE
    v_user_id     uuid;
    v_hold_amount numeric;
    v_hold_kind   public.wallet_tx_kind;
    v_existing    bigint;
    v_balance     numeric;
    v_release_tx  bigint;
BEGIN
    SELECT user_id, amount_usd, kind
      INTO v_user_id, v_hold_amount, v_hold_kind
      FROM public.wallet_transactions
     WHERE id = p_hold_tx_id;

    IF v_user_id IS NULL THEN
        RETURN NULL;
    END IF;

    IF v_hold_kind <> 'hold'::public.wallet_tx_kind THEN
        RAISE EXCEPTION 'release_hold: tx % is not a hold (kind=%)', p_hold_tx_id, v_hold_kind
            USING ERRCODE = '22023';
    END IF;

    -- Lock the wallet row BEFORE checking for an existing child settlement
    -- so concurrent release_hold / settle_hold calls serialize and cannot
    -- double-release the same hold.
    PERFORM 1 FROM public.user_wallets WHERE user_id = v_user_id FOR UPDATE;

    SELECT id INTO v_existing
      FROM public.wallet_transactions
     WHERE parent_tx_id = p_hold_tx_id
     LIMIT 1;
    IF v_existing IS NOT NULL THEN
        RETURN NULL;
    END IF;

    SELECT COALESCE(SUM(amount_usd), 0) INTO v_balance
      FROM public.wallet_transactions
     WHERE user_id = v_user_id;

    INSERT INTO public.wallet_transactions
        (user_id, kind, amount_usd, balance_after_usd,
         parent_tx_id, notes)
    VALUES
        (v_user_id, 'hold_release'::public.wallet_tx_kind,
         ABS(v_hold_amount), v_balance + ABS(v_hold_amount),
         p_hold_tx_id, p_reason)
    RETURNING id INTO v_release_tx;

    UPDATE public.user_wallets
       SET balance_usd = v_balance + ABS(v_hold_amount)
     WHERE user_id = v_user_id;

    RETURN v_release_tx;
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
    IF p_amount_usd IS NULL OR p_amount_usd <= 0 THEN
        RAISE EXCEPTION 'try_hold_for_job: p_amount_usd must be positive, got %', p_amount_usd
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
    IF p_actual_usd IS NULL OR p_actual_usd < 0 THEN
        RAISE EXCEPTION 'settle_hold: p_actual_usd must be >= 0, got %', p_actual_usd
            USING ERRCODE = '22023';
    END IF;
    IF p_hard_cap_usd IS NULL OR p_hard_cap_usd < 0 THEN
        RAISE EXCEPTION 'settle_hold: p_hard_cap_usd must be >= 0, got %', p_hard_cap_usd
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
                 tool_slug, job_id, estimated_cost_usd,
                 gpu_seconds, gpu_class,
                 parent_tx_id, failure_reason, notes)
            SELECT v_user_id, 'absorbed_variance', 0, v_balance,
                   tool_slug, job_id, v_absorbed,
                   p_gpu_seconds, p_gpu_class,
                   p_hold_tx_id, p_failure_reason,
                   'variance of ' || v_absorbed::text ||
                   ' USD exceeded balance; absorbed by Ranomics'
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

-- Explicitly revoke PUBLIC, anon, authenticated EXECUTE on all 4 wallet RPCs.
REVOKE ALL ON FUNCTION public.credit_wallet(uuid, numeric, text, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.credit_wallet(uuid, numeric, text, text, text) TO service_role;

REVOKE ALL ON FUNCTION public.release_hold(bigint, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.release_hold(bigint, text) TO service_role;

REVOKE ALL ON FUNCTION public.try_hold_for_job(uuid, numeric, text, bigint, numeric) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.try_hold_for_job(uuid, numeric, text, bigint, numeric) TO service_role;

REVOKE ALL ON FUNCTION public.settle_hold(bigint, numeric, numeric, numeric, text, text) FROM PUBLIC, anon, authenticated;
GRANT EXECUTE ON FUNCTION public.settle_hold(bigint, numeric, numeric, numeric, text, text) TO service_role;

-- Enforce at-most-one settlement/release row and at-most-one absorbed_variance
-- row per parent hold at the database constraint layer.
CREATE UNIQUE INDEX IF NOT EXISTS wallet_tx_one_settlement_per_hold
    ON public.wallet_transactions (parent_tx_id)
    WHERE parent_tx_id IS NOT NULL AND kind IN ('charge', 'hold_release');

CREATE UNIQUE INDEX IF NOT EXISTS wallet_tx_one_absorbed_per_hold
    ON public.wallet_transactions (parent_tx_id)
    WHERE parent_tx_id IS NOT NULL AND kind = 'absorbed_variance';

-- ---------------------------------------------------------------------------
-- 3. Pin search_path on all remaining functions
-- ---------------------------------------------------------------------------

ALTER FUNCTION public.open_live_run(uuid, text)
    SET search_path = public, pg_temp;
ALTER FUNCTION public.debit_live_run(bigint, numeric, numeric, text)
    SET search_path = public, pg_temp;
ALTER FUNCTION public.settle_live_run(bigint, numeric, numeric, text, text)
    SET search_path = public, pg_temp;
ALTER FUNCTION public.expire_signup_credit(uuid, numeric, bigint)
    SET search_path = public, pg_temp;
ALTER FUNCTION public.tg_user_wallets_updated_at()
    SET search_path = public, pg_temp;
ALTER FUNCTION public.backfill_candidate_page(uuid, integer, integer)
    SET search_path = public, pg_temp;
ALTER FUNCTION public.backfill_store_chain_sequences(uuid, text, text, integer, jsonb)
    SET search_path = public, pg_temp;

-- ---------------------------------------------------------------------------
-- 4. Hide secret columns via table-level REVOKE + column-level GRANT SELECT
-- ---------------------------------------------------------------------------

REVOKE ALL ON TABLE public.tool_jobs FROM PUBLIC, anon, authenticated;
GRANT SELECT (
    id, user_id, tool, preset, status, inputs, result, error,
    credits_cost, modal_function_call_id, gpu_seconds_used,
    created_at, started_at, completed_at, campaign_label,
    failure_class, campaign_id, chunk_index, attempt, target_id
) ON public.tool_jobs TO authenticated;

REVOKE ALL ON TABLE public.user_profiles FROM PUBLIC, anon, authenticated;
GRANT SELECT (
    user_id, domain_class, signup_quality, purpose, created_at,
    webhook_secret_prefix, webhook_secret_rotated_at
) ON public.user_profiles TO authenticated;

-- ---------------------------------------------------------------------------
-- 5. Drop overly permissive INSERT/DELETE RLS policies & unused DML grants
-- ---------------------------------------------------------------------------

DROP POLICY IF EXISTS lab_campaigns_self_insert ON public.lab_campaigns;
DROP POLICY IF EXISTS api_keys_self_insert ON public.api_keys;
DROP POLICY IF EXISTS tool_outputs_insert_own ON storage.objects;
DROP POLICY IF EXISTS tool_outputs_delete_own ON storage.objects;

REVOKE INSERT, UPDATE, DELETE, TRUNCATE, REFERENCES, TRIGGER
    ON ALL TABLES IN SCHEMA public
    FROM PUBLIC, anon, authenticated;
