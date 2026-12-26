-- rollout: manual
-- Risk tier: non-critical. Widen two checks and add nullable ordering columns. ANYM-1014.
SET LOCAL lock_timeout='2s';
ALTER TABLE outgoing_messages DROP CONSTRAINT outgoing_messages_body_check;
ALTER TABLE outgoing_messages ADD CONSTRAINT outgoing_messages_body_check
    CHECK(length(body) BETWEEN 1 AND 65536) NOT VALID;
ALTER TABLE outgoing_messages DROP CONSTRAINT outgoing_messages_status_check;
ALTER TABLE outgoing_messages ADD CONSTRAINT outgoing_messages_status_check CHECK(status IN
    ('queued','dispatching','sent','failed','expired','cancelled','unknown','scheduled','scheduled_cancelled','waiting_part')) NOT VALID;
ALTER TABLE outgoing_messages
    ADD COLUMN IF NOT EXISTS part_group uuid,
    ADD COLUMN IF NOT EXISTS part_number smallint CHECK(part_number BETWEEN 1 AND 60);
CREATE UNIQUE INDEX IF NOT EXISTS outgoing_part ON outgoing_messages(part_group,part_number)
    WHERE part_group IS NOT NULL;
