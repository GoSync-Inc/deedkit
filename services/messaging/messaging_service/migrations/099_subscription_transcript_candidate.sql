-- rollout: manual
-- ANYM-1007. One event from an active scoped selector, with the fields the matcher needs to
-- reconstruct the existing processing_events.artifact_version. No transcript history is stored.
CREATE OR REPLACE FUNCTION public.subscription_transcript_candidate(subscription_id uuid, event_id bigint)
RETURNS TABLE(attachment text, source_revision integer, profile_hash text, title text, summary text,
    text_content text, metadata jsonb, truncated boolean, artifact_version text)
LANGUAGE sql STABLE SECURITY DEFINER SET search_path=pg_catalog AS $$
    SELECT r.attachment,r.source_revision,r.profile_hash,r.title,r.summary,r.text_content,r.metadata,r.truncated,
        e.snapshot#>>'{processing,artifact_version}'
    FROM public.subscriptions s
    JOIN public.principals p ON p.id=s.principal AND p.enabled
    JOIN public.api_keys k ON k.id=s.key_id AND k.principal=p.id AND NOT k.revoked
    JOIN public.events e ON e.id=event_id AND e.id>s.matched_through AND e.kind='file.transcript.ready'
    JOIN public.messages m ON m.id=e.message AND m.account=e.account AND m.chat=e.snapshot->>'chat'
        AND m.revision=e.revision AND NOT m.deleted AND NOT m.purged
    JOIN public.attachments a ON a.id=e.snapshot#>>'{processing,attachment_id}' AND a.message=m.id AND a.active
    JOIN public.attachment_enrichment r ON r.attachment=a.id AND r.source_digest=a.digest
        AND r.source_revision=m.revision AND r.state='ready' AND r.kind='audio'
    WHERE s.id=subscription_id AND s.state='active' AND (s.expires_at IS NULL OR s.expires_at>statement_timestamp())
        AND k.expires_at>statement_timestamp()
        AND ARRAY['read','subscription-write']::text[] <@ p.permissions
        AND ARRAY['read','subscription-write']::text[] <@ k.permissions
        AND m.account=ANY(p.accounts) AND (p.chat_ids IS NULL OR m.chat=ANY(p.chat_ids))
        AND s.selector ? 'text_predicate' AND (s.selector->'kinds') ? 'transcript:file.transcript.ready'
        AND e.snapshot#>'{processing,source_revision}'=to_jsonb(r.source_revision)
        AND CASE WHEN s.selector ? 'sources' THEN
            (NOT (s.selector->'sources' ? 'account_ids') OR (s.selector#>'{sources,account_ids}')='null'::jsonb
                OR (s.selector#>'{sources,account_ids}') ? m.account)
            AND NOT coalesce((s.selector#>'{sources,exclude_chats}') @>
                jsonb_build_array(jsonb_build_object('account',m.account,'chat',m.chat)),false)
        ELSE s.scope_version=p.scope_version AND s.key_permission_version=k.permission_version
            AND EXISTS(SELECT FROM public.subscription_sources x
                WHERE x.subscription=s.id AND x.account=m.account AND x.chat=m.chat)
        END
$$;
REVOKE ALL ON FUNCTION public.subscription_transcript_candidate(uuid,bigint) FROM PUBLIC;
