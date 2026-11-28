-- Seed rows for schemas from v2.18.0 on: an echo carrying a region stamp.
-- Applied after seed_04_since_v2.16.0.sql.

UPDATE echoes SET transport_codes = '0a0b0c0d' WHERE id = 2;
