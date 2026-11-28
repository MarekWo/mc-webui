-- Seed rows for every fixture schema (tests/test_db_migrations.py).
--
-- Written against the oldest schema (schema_2026-03-01_e98acf6.sql): only
-- tables and columns that exist there. Later eras add their own rows in
-- seed_02_* and up. Applied with plain sqlite3 to the OLD schema, before the
-- current Database class opens the file, so the rows are exactly what an old
-- release would have left behind. Timestamps are fixed (November 2025).

-- Kosu (companion, on the device) and a repeater only known from adverts
--   kosu = 4563b1621b58 + 52 hex,  repeater = df2027d3f2ef + 52 hex
INSERT INTO device (id, public_key, name, self_info) VALUES
    (1, '9cebbd27aa0011223344556677889900aabbccddeeff00112233445566778899',
     'MarWoj Test', '{"name": "MarWoj Test", "tx_power": 22}');

INSERT INTO contacts (public_key, name, type, flags, out_path, out_path_len,
                      last_advert, adv_lat, adv_lon, source, is_protected) VALUES
    ('4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff',
     'Kosu', 1, 0, '5e34', 2, '1764000000', 50.866005, 20.669308, 'device', 1),
    ('df2027d3f2ef000102030405060708090a0b0c0d0e0f101112131415161718ee',
     'TK Zalesie', 2, 0, '', -1, NULL, NULL, NULL, 'advert', 0);

INSERT INTO channels (idx, name, secret) VALUES
    (0, 'Public', '8b3387e9c5cdea6ac9e5edbaa115cd72'),
    (1, '#mcwebui', '0123456789abcdef0123456789abcdef');

INSERT INTO channel_messages (id, channel_idx, sender, content, timestamp,
        sender_timestamp, is_own, txt_type, snr, path_len, pkt_payload, raw_json) VALUES
    (1, 0, 'Kosu', 'hello public mesh', 1764000100, 1764000099, 0, 0, 7.5, 2, 'aabbcc01', NULL),
    (2, 0, 'MarWoj Test', 'own reply on public', 1764000200, 1764000200, 1, 0, NULL, NULL, 'aabbcc02', NULL),
    (3, 1, 'Kosu', 'webui channel note', 1764000300, 1764000300, 0, 0, -3.25, 0, NULL,
        '{"type": "CHAN", "text": "Kosu: webui channel note"}');

INSERT INTO direct_messages (id, contact_pubkey, direction, content, timestamp,
        sender_timestamp, txt_type, snr, path_len, expected_ack, pkt_payload, signature, raw_json) VALUES
    (1, '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff', 'in',
        'hi there direct', 1764000400, 1764000399, 0, 6.0, 1, NULL, 'dd0001', NULL, NULL),
    (2, '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff', 'out',
        'reply direct', 1764000500, 1764000500, 0, NULL, NULL, 'a1b2c3d4', NULL, NULL, NULL),
    -- orphan: contact hard-deleted (ON DELETE SET NULL)
    (3, NULL, 'in', 'orphan direct', 1764000600, 1764000600, 0, NULL, NULL, NULL, NULL, NULL,
        '{"orphaned_from": "0badc0de"}');

INSERT INTO acks (id, expected_ack, snr, rssi, route_type, is_retry, dm_id) VALUES
    (1, 'a1b2c3d4', 6.5, -90, 'direct', 0, 2);

INSERT INTO echoes (id, pkt_payload, path, snr, direction, cm_id) VALUES
    (1, 'aabbcc02', '5e', 4.0, 'sent', 2),
    (2, 'aabbcc01', '5e34', 2.0, 'incoming', NULL);

INSERT INTO paths (id, contact_pubkey, pkt_payload, path, snr, path_len) VALUES
    (1, '4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff', 'dd0001', '5e', 6.0, 1);

INSERT INTO advertisements (id, public_key, name, type, lat, lon, timestamp, snr) VALUES
    (1, 'df2027d3f2ef000102030405060708090a0b0c0d0e0f101112131415161718ee',
        'TK Zalesie', 2, 50.1, 20.2, 1764000050, 9.0);

-- Read markers: keys as the code writes them (chan_<slot>, dm_pk_<pubkey>)
-- plus the legacy dm_name_<name> form from the JSON era
INSERT INTO read_status (key, last_seen_ts, is_muted) VALUES
    ('chan_0', 1764000150, 0),
    ('chan_1', 1764000300, 1),
    ('dm_pk_4563b1621b58000102030405060708090a0b0c0d0e0f101112131415161718ff', 1764000400, 0),
    ('dm_name_OldUser', 1700000000, 0);
