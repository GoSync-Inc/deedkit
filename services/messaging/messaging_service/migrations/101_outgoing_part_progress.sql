-- rollout: manual
-- Risk tier: critical (trigger and writing function). ANYM-1014. No data rewrite on install.
-- Requires a verified backup, schema 101 receiver and the manual migration path.
SET LOCAL lock_timeout='2s';
-- Gateway may insert the grouping columns, never status. Even an earlier
-- collector can only see the next eligible piece. Release and stop are atomic
-- with the provider receipt, including lease loss, reconciliation and expiry.
CREATE OR REPLACE FUNCTION public.outgoing_part_progress() RETURNS trigger
LANGUAGE plpgsql SET search_path=pg_catalog AS $$
BEGIN
    IF TG_OP='INSERT' THEN
        IF NEW.part_number>1 THEN NEW.status='waiting_part'; END IF;
    ELSIF OLD.status IN ('queued','dispatching') THEN
        IF NEW.status='sent' THEN
            UPDATE public.outgoing_messages SET status='queued'
                WHERE part_group=NEW.part_group AND part_number=NEW.part_number+1
                  AND status='waiting_part';
        ELSIF NEW.status IN ('unknown','failed','cancelled','expired') THEN
            UPDATE public.outgoing_messages SET status='cancelled',
                error_code='previous_part_stopped',finished_at=clock_timestamp()
                WHERE part_group=NEW.part_group AND part_number>NEW.part_number
                  AND status='waiting_part';
        END IF;
    END IF;
    RETURN NEW;
END $$;
CREATE OR REPLACE TRIGGER outgoing_part_insert BEFORE INSERT ON outgoing_messages
    FOR EACH ROW WHEN (NEW.part_group IS NOT NULL) EXECUTE FUNCTION public.outgoing_part_progress();
CREATE OR REPLACE TRIGGER outgoing_part_settle AFTER UPDATE OF status ON outgoing_messages
    FOR EACH ROW WHEN (NEW.part_group IS NOT NULL) EXECUTE FUNCTION public.outgoing_part_progress();
