CREATE OR REPLACE FUNCTION mark_provider(p_lead BIGINT, p_status TEXT, p_touch INT)
RETURNS VOID LANGUAGE plpgsql AS $$
DECLARE provider_event TEXT;
BEGIN
  UPDATE leads SET provider_queue_status=p_status WHERE id=p_lead;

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
