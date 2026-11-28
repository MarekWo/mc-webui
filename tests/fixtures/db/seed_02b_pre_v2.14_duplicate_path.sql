-- Only for schemas before v2.14.0 (no idx_cp_unique yet): the same route as
-- contact_paths id 1, stored in upper case and marked primary - what the Add
-- Path dialog could leave behind before the dedupe migration existed.
-- Applied after seed_02_since_2026-03-28.sql.

INSERT INTO contact_paths (id, contact_pubkey, path_hex, hash_size, label, is_primary, sort_order) VALUES
    (3, '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff', ' 5E34', 1, 'dup, primary', 1, 2);
