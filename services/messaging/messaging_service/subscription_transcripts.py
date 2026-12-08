"""Read a scoped processing result only while it proves the candidate readiness event."""
from .processing_events import verified_transcript


def reader_ready(c):
    # New gateway with an older database or a matcher still missing the schema-99 role grant.
    return c.execute("""SELECT f IS NOT NULL AND has_function_privilege(
        coalesce(to_regrole('messaging_subscriptions'),current_user::regrole),f,'EXECUTE') AS ready
        FROM to_regprocedure('public.subscription_transcript_candidate(uuid,bigint)') f""").fetchone()['ready']


def matching_ids(c, subscription, ids, matches):
    if not ids:
        return set()
    matched = set()
    # Text and segment metadata may be large. Stream the verified candidates across the same
    # admitted subscription transaction without materializing a journal page of transcripts.
    with c.cursor(name='subscription_transcripts') as cursor:
        cursor.itersize = 2
        cursor.execute("""SELECT i.id,r.* FROM unnest(%s::bigint[]) i(id)
            CROSS JOIN LATERAL public.subscription_transcript_candidate(%s,i.id) r""", (ids, subscription))
        for row in cursor:
            transcript = verified_transcript(row, row['artifact_version'])
            if transcript is not None and matches(transcript):
                matched.add(row['id'])
    return matched
