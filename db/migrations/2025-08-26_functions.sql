-- Function to mark outreach transitions + log event
CREATE OR REPLACE FUNCTION mark_outreach(p_lead BIGINT, p_status TEXT, p_touch INT DEFAULT NULL)
RETURNS VOID LANGUAGE plpgsql AS $$
BEGIN
  -- update outreach + optional touch
  IF p_touch IS NULL THEN
    UPDATE leads SET outreach_status=p_status WHERE id=p_lead;
  ELSE
    UPDATE leads SET outreach_status=p_status, touch_number=p_touch WHERE id=p_lead;
  END IF;

  -- log business event
  INSERT INTO lead_status_events(lead_id,event,touch_number,idempotency_key)
  VALUES (p_lead, p_status, p_touch, CONCAT(p_lead,':',p_status,':',COALESCE(p_touch,0)))
  ON CONFLICT (idempotency_key) DO NOTHING;
END$$;


-- Function to mark provider queue transitions + log event
CREATE OR REPLACE FUNCTION mark_provider(p_lead BIGINT, p_status TEXT, p_touch INT)
RETURNS VOID LANGUAGE plpgsql AS $$
DECLARE provider_event TEXT;
BEGIN
  -- update provider lane
  UPDATE leads SET provider_queue_status=p_status WHERE id=p_lead;

  -- map to provider_* event names for schedule/sent
  IF p_status='scheduled' THEN
    provider_event := 'provider_scheduled';
  ELSIF p_status='sent' THEN
    provider_event := 'provider_sent';
  ELSE
    provider_event := 'provider_'||p_status;
  END IF;

  INSERT INTO lead_status_events(lead_id,event,touch_number,idempotency_key)
  VALUES (p_lead, provider_event, p_touch, CONCAT(p_lead,':',provider_event,':',p_touch))
  ON CONFLICT (idempotency_key) DO NOTHING;
END$$;


-- Views for CRM metrics
CREATE OR REPLACE VIEW v_sender_queue AS
SELECT COUNT(*) AS instantly_in_queue
FROM leads
WHERE provider_queue_status='scheduled';

CREATE OR REPLACE VIEW v_followup_queue AS
SELECT COUNT(*) AS followups_pending
FROM leads
WHERE outreach_status='sent' AND touch_number < 5;
