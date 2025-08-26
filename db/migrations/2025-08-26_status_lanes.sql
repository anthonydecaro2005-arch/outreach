-- Drop the existing anonymous CHECK on outreach_status, then set new default + list
DO $$
DECLARE con TEXT;
BEGIN
  SELECT conname INTO con
  FROM pg_constraint
  WHERE conrelid = 'leads'::regclass
    AND contype='c'
    AND pg_get_constraintdef(oid) ILIKE '%outreach_status%IN%';
  IF con IS NOT NULL THEN
    EXECUTE format('ALTER TABLE leads DROP CONSTRAINT %I', con);
  END IF;
END$$;

ALTER TABLE leads
  ALTER COLUMN outreach_status SET DEFAULT 'not_injected',
  ADD CONSTRAINT leads_outreach_status_check
    CHECK (outreach_status IN (
      'not_injected','ready','injected_to_sender','sent',
      'video_watched','dead','instant_meeting_book','reply','reply_meeting_booked'
    ));

-- Convert existing rows from 'pending' -> 'not_injected'
UPDATE leads SET outreach_status='not_injected' WHERE outreach_status='pending';

-- Replace the events-table CHECK list (swap 'pending'->'not_injected')
DO $$
DECLARE con TEXT;
BEGIN
  SELECT conname INTO con
  FROM pg_constraint
  WHERE conrelid = 'lead_status_events'::regclass
    AND contype='c'
    AND pg_get_constraintdef(oid) ILIKE '%event IN%';
  IF con IS NOT NULL THEN
    EXECUTE format('ALTER TABLE lead_status_events DROP CONSTRAINT %I', con);
  END IF;
END$$;

ALTER TABLE lead_status_events
  ADD CONSTRAINT lead_status_events_event_check
  CHECK (event IN (
    'scraped','deduped','enriched','deduped2','verified','injected_to_sheet',
    'not_injected','ready','injected_to_sender','sent',
    'video_watched','dead','instant_meeting_book','reply','reply_meeting_booked',
    'provider_scheduled','provider_sent',
    'provider_bounced','provider_failed','provider_open','provider_click','provider_reply'
  ));
