-- A second phone line per business, answered by our own voice agent
-- (app/channels/phone, LiveKit) instead of Vapi.
--
-- 12 Oct: the Vapi line stays exactly as it is on `voice_number`; the new
-- agent gets its own number (LiveKit's free US number for now) so the two
-- can be called side by side. `scripts/phone_line.py` writes the number.

alter table businesses add column if not exists own_voice_number text unique;
