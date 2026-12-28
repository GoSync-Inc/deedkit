-- rollout: manual
-- Risk tier: non-critical (one new table with row-level security and a policy, as 086; no existing row, column or
-- grant changes; grants only on this table in the role files; docs/operations/production.md "Migration risk tiers").
-- ANYM-673: the account's own contact list as Telegram last answered it. Agents read it here and never ask Telegram
-- (owner 2026-12-28: «агенту не давать напрямую в телегу обращаться, пусть в базе данных это будет у нас»). The
-- collector's contact pass alone replaces it whole, so a removed contact's row is deleted. The time of the last complete
-- read is collector_health.operations contact_book_at. A schema-99 runtime never names this table. provider_user holds
-- the messenger's own user ID; a bound collector reaches only its own account's rows, as 086.
SET LOCAL lock_timeout='2s';
CREATE TABLE IF NOT EXISTS contact_book (
 account text NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,
 provider_user text NOT NULL CHECK(length(provider_user) BETWEEN 1 AND 128),
 first_name text,
 last_name text,
 username text,
 phone text,
 is_bot boolean NOT NULL DEFAULT false,
 PRIMARY KEY(account,provider_user),
 CHECK(account=coalesce(public.collector_bound_account(current_user::text),account)
  AND account=coalesce(public.collector_bound_account(session_user::text),account))
);
ALTER TABLE contact_book ENABLE ROW LEVEL SECURITY;
DROP POLICY IF EXISTS contact_book_account ON contact_book;
CREATE POLICY contact_book_account ON contact_book
 USING (account=coalesce(public.collector_bound_account(current_user::text),account)
  AND account=coalesce(public.collector_bound_account(session_user::text),account))
 WITH CHECK (account=coalesce(public.collector_bound_account(current_user::text),account)
  AND account=coalesce(public.collector_bound_account(session_user::text),account));
