-- Run as owner. No password here. Assign LOGIN membership separately using secrets.
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname='messaging_gateway') THEN
        CREATE ROLE messaging_gateway NOLOGIN;
    END IF;
END $$;
GRANT USAGE ON SCHEMA public TO messaging_gateway;
GRANT SELECT ON probe_metadata,accounts,principals,api_keys,chats,messages,attachments,
    events,feed_counter,source_status,media_jobs,message_revisions TO messaging_gateway;
GRANT SELECT,INSERT,UPDATE,DELETE ON consumers,deliveries,download_grants TO messaging_gateway;
GRANT SELECT ON reviews,review_sources TO messaging_gateway;
GRANT SELECT ON sender_profiles TO messaging_gateway;
GRANT SELECT ON attachment_text TO messaging_gateway;
GRANT INSERT(position,principal,request_id,message,revision,result_ref) ON reviews TO messaging_gateway;
GRANT INSERT(review,message,revision) ON review_sources TO messaging_gateway;
GRANT SELECT,UPDATE(value) ON review_counter TO messaging_gateway;
GRANT INSERT(principal,key_id,operation,outcome,error_code,resource_ids) ON audit_log TO messaging_gateway;
-- Audit rows are append-only to the gateway. No SELECT/UPDATE/DELETE; no grants
-- on credentials, ACL mutation, DDL, provider sessions or collector ownership.
GRANT SELECT ON message_metadata,attachment_enrichment,collector_health,collector_chats,whatsapp_checkpoints TO messaging_gateway;

GRANT SELECT ON attachment_text_chunks,attachment_enrichment_chunks TO messaging_gateway;
GRANT SELECT ON message_conflicts TO messaging_gateway;

GRANT SELECT ON processing_profiles TO messaging_gateway;
GRANT SELECT(account,expires_at) ON collector_leases TO messaging_gateway;
GRANT SELECT ON whatsapp_identity_observations TO messaging_gateway;
GRANT SELECT ON account_policies TO messaging_gateway;
GRANT SELECT ON outgoing_messages TO messaging_gateway;
GRANT SELECT(epoch) ON collector_leases TO messaging_gateway;
GRANT INSERT(principal,key_id,scope_version,key_permission_version,request_id,request_hash,account,chat,
    provider_chat,body,reply_provider_id,source_text,source_format,render_artifact,render_policy,preview_digest) ON outgoing_messages TO messaging_gateway;
GRANT SELECT ON message_receipts,receipt_event_jobs,receipt_event_publications TO messaging_gateway;
GRANT SELECT ON messenger_commands TO messaging_gateway;
GRANT INSERT(principal,key_id,scope_version,key_permission_version,request_id,request_hash,
    account,chat,message,expected_revision,operation,permission,mutation,payload,preview_digest)
    ON messenger_commands TO messaging_gateway;
-- ANYM-546: messages_send preview records (unbound ones age out) and composite parent records.
GRANT SELECT,INSERT,UPDATE,DELETE ON send_previews TO messaging_gateway;
GRANT SELECT,INSERT,UPDATE ON send_intents TO messaging_gateway;
-- Definitions are credential-bound in the shared application authorization.
-- Matching is a separate least-privilege worker, never a gateway write path.
GRANT SELECT,INSERT,UPDATE ON subscriptions TO messaging_gateway;
GRANT SELECT,INSERT ON subscription_sources TO messaging_gateway;
GRANT SELECT ON subscription_matches TO messaging_gateway;
GRANT SELECT ON chat_read_observations TO messaging_gateway;
GRANT SELECT ON owner_message_reads TO messaging_gateway;
GRANT SELECT,INSERT,UPDATE,DELETE ON reply_dismissals TO messaging_gateway;
GRANT SELECT,INSERT,UPDATE,DELETE ON reply_snoozes TO messaging_gateway;
GRANT SELECT,INSERT,DELETE,UPDATE(reason,note,updated_at) ON reply_mutes TO messaging_gateway;
GRANT SELECT,INSERT,UPDATE ON file_uploads TO messaging_gateway;
GRANT SELECT ON media_reservations TO messaging_gateway;
-- Schedule only existing originals; no state, source, attempt or lease mutation.
GRANT UPDATE(requested_until,request_key_digest) ON media_jobs TO messaging_gateway;

-- Separate subscription consumption, local feedback and opaque receiver binding.
GRANT SELECT,INSERT,UPDATE ON subscription_consumption TO messaging_gateway;
GRANT SELECT,INSERT,UPDATE,DELETE ON subscription_receipts TO messaging_gateway;
GRANT SELECT(id,principal,key_id,enabled) ON subscription_receivers TO messaging_gateway;
GRANT SELECT,INSERT,UPDATE,DELETE ON subscription_delivery TO messaging_gateway;
GRANT SELECT,INSERT ON subscription_outbox TO messaging_gateway;
GRANT UPDATE(state,finished_at,error_code) ON subscription_outbox TO messaging_gateway;
-- Schema 38: inspect held hints; a same-receiver reconfiguration carries them to its version.
GRANT SELECT ON subscription_hint_windows TO messaging_gateway;
GRANT UPDATE(subscription_version,due_at,silence_state,silence_fired_at,silence_due_at,
    silence_held_reason,updated_at) ON subscription_hint_windows TO messaging_gateway;
-- Schema 39: submission columns only; disposition fields are the operator's (ANYM-343).
GRANT SELECT ON agent_feedback TO messaging_gateway;
REVOKE INSERT,UPDATE ON agent_feedback FROM messaging_gateway;
GRANT INSERT(principal,key_id,request_id,request_hash,category,description,operation,refs)
    ON agent_feedback TO messaging_gateway;
-- Managed originals and descriptions are separate from immutable receipts.
GRANT SELECT ON attachment_residency,attachment_eviction_journal,
    attachment_understanding,file_understanding_profiles TO messaging_gateway;
GRANT EXECUTE ON FUNCTION public.touch_original(text,bigint) TO messaging_gateway;
-- ANYM-1017: an agent marks one original to keep, or as not needed (file_keeping.py); presence stays the worker's.
GRANT UPDATE(pinned,last_accessed_at,updated_at) ON attachment_residency TO messaging_gateway;
GRANT EXECUTE ON FUNCTION public.queue_managed_original(text) TO messaging_gateway;
-- ANYM-699: an explicit request wakes one queued job that waits out a long retry backoff (066).
GRANT EXECUTE ON FUNCTION public.wake_media_job(text) TO messaging_gateway;
-- Cold-first rehydration (ANYM-350): queue a restore of a verified R2 copy.
-- Without these grants the request path keeps the provider re-download.
GRANT SELECT ON attachment_cold_copies TO messaging_gateway;
GRANT UPDATE(restore_state,restore_attachment,restore_requested_at,restore_finished_at,restore_error)
    ON attachment_cold_copies TO messaging_gateway;
-- Owner-made person links (ANYM-283): read only; the owner CLI writes them.
GRANT SELECT ON person_links TO messaging_gateway;
-- Deletion status in get_sync_status (ANYM-511): content-free purge marks and chat cutoffs.
GRANT SELECT ON message_purges,chat_tombstones TO messaging_gateway;
-- Schema 48: the hint dispatcher's liveness row (ANYM-518), read by capabilities.
GRANT SELECT ON subscription_dispatcher_heartbeat TO messaging_gateway;
-- Schema 49 (ANYM-519): self-service endpoints. Header values and signing secrets are write-only here:
-- INSERT and UPDATE, never SELECT (no RETURNING or SET reads them either); only the dispatcher reads them.
-- signing_secret UPDATE exists only to clear it on delete. Privilege separation, not encryption.
GRANT SELECT(id,principal,key_id,request_id,request_hash,url,host,label,header_names,headers_fingerprint,
    secret_fingerprint,pending_fingerprint,rotation_started_at,state,version,created_at,updated_at)
    ON delivery_endpoints TO messaging_gateway;
GRANT INSERT(principal,key_id,request_id,request_hash,url,host,label,header_names,headers_fingerprint,
    secret_fingerprint,header_values,signing_secret) ON delivery_endpoints TO messaging_gateway;
GRANT UPDATE(header_names,headers_fingerprint,header_values,pending_secret,pending_fingerprint,rotation_started_at,
    signing_secret,state,version,updated_at) ON delivery_endpoints TO messaging_gateway;
GRANT SELECT,INSERT ON delivery_endpoint_tests TO messaging_gateway;
GRANT UPDATE(state,finished_at,error_code) ON delivery_endpoint_tests TO messaging_gateway;
-- Schema 61 (ANYM-520): list_delivery_attempts and delivery_health read the owning key's attempt log.
GRANT SELECT ON delivery_attempts TO messaging_gateway;
-- Schema 50 (ANYM-534): only this component's heartbeat row (row-level security).
GRANT SELECT,INSERT,UPDATE ON component_heartbeats TO messaging_gateway;
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_policies WHERE tablename='component_heartbeats' AND policyname='messaging_gateway_beat') THEN
        CREATE POLICY messaging_gateway_beat ON component_heartbeats TO messaging_gateway USING (component='api') WITH CHECK (component='api');
    END IF;
END $$;
-- Schema 53 (ANYM-548): the owner's preferred channel per person and purpose, read only; the owner CLI writes it.
GRANT SELECT ON person_preferences TO messaging_gateway;
-- Schema 56 (ANYM-562): read module streams and pages, ACK the module position, re-arm a held stream.
GRANT SELECT ON module_events,module_event_counter,subscription_module_sources,subscription_module_matches,
    module_source_health TO messaging_gateway;
GRANT SELECT,INSERT ON subscription_module_streams TO messaging_gateway;
GRANT UPDATE(matched_through,acked_through,gap,blocked_reason,rollback_hold) ON subscription_module_streams
    TO messaging_gateway;
-- Schema 57 (ANYM-621): sync status shows each account's conflict re-evaluation progress, read only.
GRANT SELECT ON conflict_reevaluations TO messaging_gateway;
-- Schema 58 (ANYM-575): the module router's open gaps mark a source's coverage incomplete in get_subscription.
GRANT SELECT ON module_router_gaps TO messaging_gateway;
-- Schema 69 (ANYM-816): account media status counts recovery states.
GRANT SELECT ON media_recovery TO messaging_gateway;
-- Schema 70 (ANYM-824): get_subscription reads the definition's per-day matcher counts; a compact event read
-- adds its reads_compact count (ANYM-826). Counts only; no DELETE (retention is the matcher's).
GRANT SELECT,INSERT,UPDATE ON subscription_activity TO messaging_gateway;
-- Schema 71 (ANYM-837): a send_message menu choice names its menu in outgoing_messages.menu_choice.
GRANT INSERT(menu_choice) ON outgoing_messages TO messaging_gateway;
-- Schema 92 (ANYM-986): a send may carry await_reply; the API-side job (await_reply.py) marks its outcome. Only the
-- columns migration 092 adds; the send's own columns stay as granted above.
GRANT INSERT(await_reply,await_state) ON outgoing_messages TO messaging_gateway;
GRANT UPDATE(await_state,await_subscription_id,await_reason) ON outgoing_messages TO messaging_gateway;
-- Schema 73 (ANYM-848): an agent's own wake targets and their subscription bindings. No DELETE on targets (a delete
-- is a soft one); bindings are replaced and removed by the owning key's calls.
GRANT SELECT,INSERT ON wake_targets TO messaging_gateway;
GRANT UPDATE(thread,state,disabled_reason,confirmation,version,updated_at) ON wake_targets TO messaging_gateway;
GRANT SELECT,INSERT,DELETE ON wake_target_subscriptions TO messaging_gateway;
-- Schema 76 (ANYM-907, read by ANYM-909): each chat's negotiation, its source references and times. No write.
GRANT SELECT ON negotiations,negotiation_sources,negotiation_times TO messaging_gateway;
-- Schema 77 (ANYM-851): get_file_text content='structured' reads a document's stored Markdown version and whether
-- the worker serves the account; read only.
GRANT SELECT ON attachment_structure,structure_profiles TO messaging_gateway;
-- Schema 78 (ANYM-914): source status shows which host owns each provider session; read only.
GRANT SELECT ON session_claims TO messaging_gateway;
-- Schema 83 (ANYM-921): message reads show a poll's counts and who chose which option; read only.
GRANT SELECT ON poll_results,poll_voters TO messaging_gateway;
-- Schema 84 (ANYM-920): message reads show a Telegram poll's total, the owner's choice and voter names; read only.
GRANT SELECT ON telegram_polls TO messaging_gateway;
-- Schema 90 (ANYM-564): read links and each call source's generation (fetch, views); insert a call source and its
-- generation only after module_links.admit read the principal's live link under the request's ACL lock. No link
-- write: only the owner CLI writes links.
GRANT SELECT ON module_links,subscription_module_links TO messaging_gateway;
GRANT INSERT ON subscription_module_sources,subscription_module_links TO messaging_gateway;
-- Schema 94 (ANYM-988): export_feedback_metadata shows the feedback loop's released summary beside each item's metadata
-- (a maintainer key only, checked by the operation's permission); read only. The operator's owner connection writes it.
GRANT SELECT ON feedback_projections TO messaging_gateway;
-- Schema 95 (ANYM-989): a new submission journals its feedback.received event only through this definer function, which
-- reads the row's category itself and takes the module journal's counter lock; the API role has no other access to the
-- module journal's writer. PUBLIC lost EXECUTE in the migration (and in the restore step of Store.migrate).
GRANT EXECUTE ON FUNCTION public.publish_feedback_received(uuid) TO messaging_gateway;
-- Schema 96 (ANYM-992): a maintainer key's status write goes through this definer function only (accepted, declined or
-- duplicate; compare-and-set; idempotent by request ID; the status event in the same transaction); the API role still has no
-- UPDATE of agent_feedback and no privilege on feedback_triage_requests. PUBLIC lost EXECUTE in the migration.
GRANT EXECUTE ON FUNCTION public.set_feedback_triage(uuid,text,text,uuid,text,text,timestamptz,text,uuid,text) TO messaging_gateway;

-- ANYM-997/schema97: only new Android metadata/outbox tables; activation stays root-only.
GRANT SELECT ON android_wake_bindings TO messaging_gateway;
GRANT UPDATE(journal_id,after_seq) ON android_wake_bindings TO messaging_gateway;
GRANT SELECT,INSERT ON android_wake_intents TO messaging_gateway;
GRANT EXECUTE ON FUNCTION public.lock_android_wake_binding(text,uuid,text) TO messaging_gateway;

-- ANYM-997: ingestion checks the matcher and dispatcher versions and freshness before advancing the source cursor.
DO $$ BEGIN
    IF NOT EXISTS (SELECT FROM pg_policies WHERE tablename='component_heartbeats' AND policyname='messaging_gateway_delivery_beat_read') THEN
        CREATE POLICY messaging_gateway_delivery_beat_read ON component_heartbeats FOR SELECT TO messaging_gateway
            USING (component IN ('matcher','dispatcher'));
    END IF;
END $$;

-- ANYM-986: persist the caller-selected endpoint alongside the confirmed send.
GRANT INSERT(reply_endpoint_id) ON outgoing_messages TO messaging_gateway;

-- Schema 100 (ANYM-1014): the next piece becomes eligible only on a successful predecessor.
GRANT INSERT(part_group,part_number) ON outgoing_messages TO messaging_gateway;
