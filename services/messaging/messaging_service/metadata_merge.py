"""The SQL merge of a repeated observation into message_metadata (archive.py, Archive._ingest_metadata)."""
# The stored metadata after one more observation; the upsert also compares it, so an equal result writes nothing.
METADATA_MERGE='''CASE WHEN message_metadata.revision=excluded.revision
    -- A kept keyboard is never overwritten by a same-version observation: a different one is a
    -- later edit (ANYM-658), and only that makes a revision. A missing one is completed.
    THEN message_metadata.metadata || (jsonb_strip_nulls(excluded.metadata) -
        CASE WHEN message_metadata.metadata ? 'buttons' THEN ARRAY['buttons'] ELSE ARRAY[]::text[] END) ||
        -- A sparser re-read of the same stated origin keeps the fields it already named;
        -- a conflicting ID or time is another origin and replaces it.
        CASE WHEN message_metadata.metadata->'forward_origin'->'kind'=excluded.metadata->'forward_origin'->'kind'
            AND NOT EXISTS(SELECT 1 FROM jsonb_each(CASE WHEN jsonb_typeof(excluded.metadata->'forward_origin')='object'
                    THEN excluded.metadata->'forward_origin' ELSE '{}'::jsonb END) o
                WHERE o.key IN ('sender_id','chat_id','provider_message_id','sent_at')
                AND message_metadata.metadata->'forward_origin'->o.key IS DISTINCT FROM o.value
                AND message_metadata.metadata->'forward_origin' ? o.key)
            THEN jsonb_build_object('forward_origin',message_metadata.metadata->'forward_origin' ||
                jsonb_strip_nulls(excluded.metadata->'forward_origin'))
            ELSE '{}'::jsonb END
    ELSE excluded.metadata END'''
