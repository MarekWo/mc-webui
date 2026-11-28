-- Seed rows for schemas from 2026-03-28 (bd59826) on: settings, ignore and
-- block lists, configured paths, no_auto_flood and DM delivery tracking.
-- Applied after seed_01_core.sql.

UPDATE contacts SET no_auto_flood = 1
    WHERE public_key = '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff';

UPDATE direct_messages SET delivery_status = 'delivered', delivery_attempt = 1,
        delivery_max_attempts = 3, delivery_path = '5e34'
    WHERE id = 2;

INSERT INTO app_settings (key, value) VALUES
    ('manual_add_contacts', 'true'),
    ('retention', '{"enabled": true, "days": 90}');

INSERT INTO ignored_contacts (public_key) VALUES
    ('df2027d3f2ef000102030405060708090a0b0c0d0e0f101112131415161718ee');

INSERT INTO blocked_names (name) VALUES ('SpamBot');

INSERT INTO contact_paths (id, contact_pubkey, path_hex, hash_size, label, is_primary, sort_order) VALUES
    (1, '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff', '5e34', 1, 'via Zalesie', 0, 0),
    (2, '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff', 'a1b2c3', 1, 'long way', 0, 1);
