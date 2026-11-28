-- Seed rows for schemas from v2.16.0 on: a channel on a notification profile.
-- Applied after seed_03_since_v2.1.0.sql.

UPDATE read_status SET notify_profile = 'p-mentions' WHERE key = 'chan_0';
