-- Migration 0052: Security hardening round 2 (storage tool-inputs write policies + api_keys column SELECT)
--
-- 1. Drop direct authenticated INSERT/DELETE policies on storage.objects for
--    the `tool-inputs` bucket. All input uploads, PDB preflight validation,
--    and retention purges execute server-side via Flask using service_role
--    (shared/storage.py). Leaving authenticated INSERT/DELETE enabled allowed
--    any holder of a Supabase JWT to overwrite or delete `tool-inputs/{uid}/...`
--    objects after Flask preflight passed (for example mid-campaign before
--    subsequent chunks re-presign target_storage_path).
-- 2. Restrict authenticated SELECT on public.api_keys to non-secret columns
--    (omitting `hashed_token`), matching tool_jobs, user_profiles, and
--    lab_campaigns.

DROP POLICY IF EXISTS tool_inputs_insert_own ON storage.objects;
DROP POLICY IF EXISTS tool_inputs_delete_own ON storage.objects;

REVOKE ALL ON TABLE public.api_keys FROM PUBLIC, anon, authenticated;
GRANT SELECT (
    id,
    user_id,
    prefix,
    role,
    label,
    created_at,
    last_used_at,
    revoked_at,
    expires_at
) ON TABLE public.api_keys TO authenticated;
GRANT ALL ON TABLE public.api_keys TO service_role;
