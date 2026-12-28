-- Operator-only grant template. Run in the archive database after migrations.
-- Set the password separately through a private operator connection; no secret here.
-- Account isolation (schema 37): install one copy per account under its own role name and
-- bind it with INSERT INTO collector_account_roles(role_name,account). A bound role writes
-- only its account's rows; an unbound role keeps these grants for every account.
DO $$ BEGIN
    IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname='messaging_collector') THEN
        CREATE ROLE messaging_collector LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE
            NOREPLICATION NOBYPASSRLS NOINHERIT;
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO messaging_collector;
GRANT SELECT ON accounts,account_policies,probe_metadata,archive_migrations TO messaging_collector;
GRANT SELECT,INSERT,UPDATE ON collector_leases,collector_chats,provider_tombstones,whatsapp_checkpoints,
    chats,messages,attachments,ingest_receipts,message_revisions,media_jobs,sender_profiles TO messaging_collector;
GRANT SELECT,UPDATE ON source_status,feed_counter TO messaging_collector;
GRANT SELECT,INSERT ON events TO messaging_collector;
-- No access to token hashes, consumers, grants, arbitrary DDL or role administration.
GRANT SELECT,INSERT,UPDATE ON message_metadata,collector_health TO messaging_collector;
GRANT SELECT,INSERT,UPDATE ON message_conflicts TO messaging_collector;
GRANT SELECT,INSERT,UPDATE ON whatsapp_identity_observations TO messaging_collector;
GRANT SELECT,INSERT,UPDATE,DELETE ON media_reservations TO messaging_collector;
-- Outbound dispatch rechecks only policy and public key metadata, never token hashes.
GRANT SELECT(id,accounts,chat_ids,permissions,enabled,scope_version) ON principals TO messaging_collector;
GRANT SELECT(id,principal,revoked,expires_at,permissions,permission_version) ON api_keys TO messaging_collector;
-- Rich payloads are immutable to the collector; it dispatches stored output only.
GRANT SELECT ON outgoing_messages TO messaging_collector;
GRANT UPDATE(status,started_at,finished_at,lease_epoch,provider_message_id,error_code,archive_reference)
    ON outgoing_messages TO messaging_collector;
GRANT INSERT(principal,key_id,operation,outcome,error_code,resource_ids,actor) ON audit_log TO messaging_collector;
-- Provider proofs are immutable; only bounded publication cursors may advance.
GRANT SELECT,INSERT ON message_receipts,receipt_event_jobs,receipt_event_publications TO messaging_collector;
GRANT UPDATE(cursor_id,complete) ON receipt_event_jobs TO messaging_collector;
GRANT UPDATE(receipt,state,published_at) ON receipt_event_publications TO messaging_collector;
GRANT SELECT ON messenger_commands TO messaging_collector;
GRANT UPDATE(status,started_at,finished_at,lease_epoch,result,error_code)
    ON messenger_commands TO messaging_collector;
GRANT SELECT,INSERT,UPDATE ON chat_read_observations TO messaging_collector;
GRANT SELECT ON file_uploads TO messaging_collector;
-- Media admission counts the capacity leases of in-flight cold restores (ANYM-350).
GRANT SELECT ON attachment_cold_copies TO messaging_collector;

-- Verified original publication changes residency, never retained CAS identity.
GRANT EXECUTE ON FUNCTION public.register_resident_original(text,bigint) TO messaging_collector;
-- Schema 37: a restore without ACLs reopens the owner-powered readiness publishers to
-- PUBLIC, which would let a bound collector write another account's events; close them.
DO $$ BEGIN
    IF to_regprocedure('public.publish_processing_event(text[],text,text,text,text,jsonb)') IS NOT NULL THEN
        REVOKE ALL ON FUNCTION public.publish_processing_event(text[],text,text,text,text,jsonb),
            public.publish_file_text_event(text,text,text,text,jsonb),
            public.publish_file_enrichment_event(text,text,text,text,jsonb) FROM PUBLIC;
    END IF;
END $$;
-- Schema 42: WhatsApp owner read receipts (ANYM-275).
GRANT SELECT,INSERT,UPDATE ON owner_message_reads TO messaging_collector;
-- Schema 57 (ANYM-621): each collector keeps its own account's conflict re-evaluation progress; the key columns
-- are not updatable, so a bound collector cannot move another account's row to its own (the CHECK sees NEW only).
GRANT SELECT,INSERT,UPDATE(cursor,watermark,done_at,last_error) ON conflict_reevaluations TO messaging_collector;
-- ANYM-805 (owner 2026-11-06): which chats are groups or channels that no active subscription names
-- (media_policy.ON_REQUEST_CHATS); these columns only.
GRANT SELECT(subscription,account,chat) ON subscription_sources TO messaging_collector;
GRANT SELECT(id,state,expires_at,closed_at) ON subscriptions TO messaging_collector;
-- Schema 69 (ANYM-816): an operator-queued recovery of a failed original; the collector claims it and records the
-- outcome. It never inserts a row (the operator command does) and never changes a row's job, account or run.
GRANT SELECT,UPDATE(state,attempts,next_due,lease_until,refusal_reason,last_code,updated_at) ON media_recovery TO messaging_collector;
-- Schema 78 (ANYM-914): the account's provider-session claim. The collector acquires, refreshes and releases its own
-- row by compare-and-set (session_claim.py); it never deletes one.
GRANT SELECT,INSERT,UPDATE ON session_claims TO messaging_collector;
-- Schema 83 (ANYM-921): a WhatsApp poll's results, voters and each voter's newest vote time. Ingest upserts the counts
-- and the vote time and replaces a voter's rows (the only DELETE); a bound role reaches only its own account's rows
-- (the tables' row-level security).
GRANT SELECT,INSERT,UPDATE ON poll_results,poll_votes TO messaging_collector;
GRANT SELECT,INSERT,DELETE ON poll_voters TO messaging_collector;
-- Schema 84 (ANYM-920): a Telegram poll's ID, option keys, Telegram's total, the owner's choice and the voter-list read.
-- Ingest inserts and updates its own account's rows (the table's row-level security); it never deletes one.
GRANT SELECT,INSERT,UPDATE ON telegram_polls TO messaging_collector;
-- Schema 86 (ANYM-919): the birthday pass writes an active contact's birthday or hidden and deletes the row of a user
-- who is no longer active; list_birthdays reads it. Its own account's rows only (the table's row-level security).
GRANT SELECT,INSERT,UPDATE,DELETE ON contact_birthdays TO messaging_collector;
-- Schema 87 (ANYM-464): a scheduled send or send_file rests in 'scheduled'; the collector records Telegram's
-- scheduled-list ID and time, a move or app edit, a cancellation reason and its one overdue check. Nothing else.
GRANT UPDATE(schedule_at,scheduled_message_id,cancel_reason,edited_in_app,schedule_checked_at)
    ON outgoing_messages,messenger_commands TO messaging_collector;
-- Schema 100 (ANYM-673): the contact pass replaces the account's stored contact list; list_contacts and get_contact read
-- it. Its own account's rows only (the table's row-level security).
GRANT SELECT,INSERT,UPDATE,DELETE ON contact_book TO messaging_collector;
