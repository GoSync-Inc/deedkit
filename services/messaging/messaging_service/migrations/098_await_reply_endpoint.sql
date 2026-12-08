-- rollout: manual
-- ANYM-986: legacy workers scan only 'pending'. A selected endpoint waits for a worker
-- that understands it, including during rollback. Old rows retain the original state.
SET LOCAL lock_timeout='2s';
ALTER TABLE outgoing_messages ADD COLUMN IF NOT EXISTS reply_endpoint_id uuid
    CONSTRAINT outgoing_reply_endpoint_state CHECK (
        (reply_endpoint_id IS NULL AND await_state IS DISTINCT FROM 'pending_endpoint') OR
        (reply_endpoint_id IS NOT NULL AND await_state IS NOT NULL AND await_state <> 'pending'));
ALTER TABLE outgoing_messages DROP CONSTRAINT outgoing_await_state_values;
ALTER TABLE outgoing_messages ADD CONSTRAINT outgoing_await_state_values
    CHECK (await_state IN ('pending','created','refused','pending_endpoint')) NOT VALID;
CREATE INDEX IF NOT EXISTS outgoing_await_selected_pending ON outgoing_messages(created_at)
    WHERE await_state='pending_endpoint';
