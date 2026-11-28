-- Seed rows for schemas from v2.1.0 on: regions and channel scopes, My
-- Repeaters, analyzers, observer brokers, channel favourites, raw_packet,
-- echo hash_size and DM delivery_path_hash_size.
-- Applied after seed_02_*.

INSERT INTO regions (id, name, key_hex, is_default) VALUES
    (1, 'pl-ma', '00112233445566778899aabbccddeeff', 1);

INSERT INTO channel_scopes (channel_idx, region_id) VALUES (1, 1);

INSERT INTO repeaters (public_key, password, last_login_role) VALUES
    ('df2027d3f2ef000102030405060708090a0b0c0d0e0f101112131415161718ee', 'secret', 'admin');

INSERT INTO analyzers (id, name, url_template, is_default) VALUES
    (1, 'Custom analyzer', 'https://analyzer.example/packets/{packetHash}', 1);

INSERT INTO observer_brokers (id, name, host, port) VALUES
    (1, 'Local broker', 'mqtt.example', 1883);

UPDATE read_status SET is_favorite = 1 WHERE key = 'chan_1';

UPDATE channel_messages SET raw_packet = '1500aabbcc02' WHERE id = 2;

UPDATE echoes SET hash_size = 2 WHERE id = 2;

UPDATE direct_messages SET delivery_path_hash_size = 2 WHERE id = 2;
