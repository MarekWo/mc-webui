"""Contract cases of the own device (G5), and the settings of the fake radio."""

from meshcore.events import Event, EventType

from tests.fakes import APPSTART_SETTERS, OK, SELF_PUBKEY

V1 = '/api/v1'
SELF = {'public_key': SELF_PUBKEY, 'name': 'MarWoj', 'adv_type': 1, 'tx_power': 20,
        'max_tx_power': 22, 'adv_lat': 52.1, 'adv_lon': 21.0, 'multi_acks': 0,
        'adv_loc_policy': 1, 'telemetry_mode_base': 1, 'telemetry_mode_loc': 0,
        'telemetry_mode_env': 2, 'manual_add_contacts': True, 'radio_freq': 869.618,
        'radio_bw': 62.5, 'radio_sf': 8, 'radio_cr': 8}
ABOUT = {'fw ver': 14, 'ver': 'v1.18.0', 'fw_build': '1 Oct 2026', 'model': 'Heltec V3',
         'max_contacts': 350, 'max_channels': 40, 'path_hash_mode': 1, 'repeat': False,
         'ble_pin': 123456}


class Settings:
    """A radio that keeps settings as the firmware does, behind its commands."""

    def __init__(self, device):
        self.info, self.about = dict(SELF), dict(ABOUT)
        self.clock = 1764000000
        commands = device.commands
        commands.default('send_appstart', lambda c: Event(EventType.SELF_INFO, dict(self.info)))
        commands.default('send_device_query',
                         lambda c: Event(EventType.DEVICE_INFO, dict(self.about)))
        commands.default('get_time', lambda c: Event(EventType.CURRENT_TIME, {'time': self.clock}))
        commands.default('get_bat', Event(EventType.BATTERY, {
            'level': 4100, 'used_kb': 10, 'total_kb': 100}))
        commands.default('get_stats_core', Event(EventType.STATS_CORE, {
            'battery_mv': 4090, 'uptime_secs': 60, 'errors': 0, 'queue_len': 1}))
        commands.default('get_stats_radio', Event(EventType.STATS_RADIO, {
            'noise_floor': -110, 'last_rssi': -90, 'last_snr': 5.25, 'tx_air_secs': 3,
            'rx_air_secs': 4, 'secret': 'x'}))
        commands.default('get_stats_packets', Event(EventType.STATS_PACKETS, {
            'recv': 1, 'sent': 2, 'flood_tx': 1, 'direct_tx': 1, 'flood_rx': 1, 'direct_rx': 0,
            'recv_errors': None}))
        for name in ('set_name', 'set_coords', 'set_tx_power', 'set_radio', 'set_path_hash_mode',
                     'set_other_params_from_infos', 'set_time'):
            commands.default(name, getattr(self, f'_{name}'))

        for name, key in APPSTART_SETTERS.items():
            commands.default(name, lambda c, key=key: self.info.update({key: c.args[0]}) or OK)

    def _set_name(self, call):
        self.info['name'] = call.args[0]
        return OK

    def _set_coords(self, call):
        lat, lon = call.args
        self.info.update(adv_lat=int(lat * 1e6) / 1e6, adv_lon=int(lon * 1e6) / 1e6)
        return OK

    def _set_tx_power(self, call):
        self.info['tx_power'] = int(call.args[0]).to_bytes(4, 'little')[0]
        return OK

    def _set_radio(self, call):
        freq, bw, sf, cr = call.args
        self.info.update(radio_freq=int(freq * 1000) / 1000, radio_bw=int(bw * 1000) / 1000,
                         radio_sf=sf, radio_cr=cr)
        self.about['repeat'] = bool(call.kwargs.get('repeat'))
        return OK

    def _set_path_hash_mode(self, call):
        self.about['path_hash_mode'] = call.args[0]
        return OK

    def _set_other_params_from_infos(self, call):
        for key in ('manual_add_contacts', 'telemetry_mode_base', 'telemetry_mode_loc',
                    'telemetry_mode_env', 'adv_loc_policy', 'multi_acks'):
            self.info[key] = call.args[0][key]
        return OK

    def _set_time(self, call):
        if call.args[0] < self.clock:
            return Event(EventType.ERROR, {'error_code': 6})
        self.clock = call.args[0]
        return OK


def fill(db, device):
    db.set_device_info(SELF_PUBKEY, 'MarWoj', None)
    db.update_device_info(SELF_PUBKEY, self_info=SELF,
                          device_info={k: v for k, v in ABOUT.items() if k != 'ble_pin'})
    device.dm._self_info = dict(SELF)
    return Settings(device)


def _device(ctx):
    ctx.settings = fill(ctx.db, ctx.device)


def _read(ctx):
    _device(ctx)
    ctx.device.dm.device_admin.refresh_stats()


def cases(Case):
    stats = f'{V1}/device/stats'

    def operation(kind, params=None, check=None):
        return Case('POST', f'{V1}/operations', 200, 'owner', radio=True, setup=_device,
                    json={'kind': kind, 'params': params or {}}, name=kind,
                    check=lambda ctx, b: b['operation']['state'] == 'succeeded'
                    and (check is None or check(b['operation']['result'])))

    return [
        Case('GET', f'{V1}/device', 200, 'owner', radio=True, setup=_device, name='details',
             check=lambda ctx, b: b['device']['model'] == 'Heltec V3'
             and b['device']['limits']['contacts_max'] == 350
             and b['device']['telemetry'] == {'base': 'contacts', 'location': 'nobody',
                                              'environment': 'everyone'}),
        Case('GET', f'{V1}/device', 200, 'viewer', radio=True, setup=_device,
             name='details, viewer', check=lambda ctx, b: b['device']['hash_size'] == 2
             and all(b['device'][k] is None for k in (
                 'advert_location', 'telemetry', 'multi_acks', 'manual_add', 'lat'))),
        Case('GET', stats, 200, 'viewer', name='never read',
             check=lambda ctx, b: b['stats']['read_at'] is None and b['stats']['radio'] is None
             and b['stats']['database']['contacts'] == 0),
        Case('GET', stats, 200, 'viewer', radio=True, setup=_read,
             check=lambda ctx, b: b['stats']['battery_mv'] == 4100
             and b['stats']['storage'] == {'used_kb': 10, 'total_kb': 100}
             and b['stats']['packets']['sent'] == 2 and b['stats']['read_at'] > 0),
        operation('device.stats', check=lambda r: r['uptime_secs'] == 60),
        operation('device.configure', {'name': 'New', 'hash_size': 3},
                  check=lambda r: r == {'fields': {'name': {'status': 'applied'},
                                                   'hash_size': {'status': 'applied'}},
                                        'name': 'New'}),
        operation('device.advert', {'flood': True},
                  check=lambda r: r == {'sent': True, 'flood': True}),
        operation('device.reboot', check=lambda r: r == {'rebooting': True}),
        operation('device.time', check=lambda r: r['radio_time'] - r['server_time'] == r['offset']),
        operation('device.sync_clock', check=lambda r: r['outcome'] == 'in_sync'),
        Case('POST', f'{V1}/operations', 400, 'owner', radio=True, setup=_device,
             json={'kind': 'device.configure', 'params': {'tx_power': 23}},
             name='over the maximum'),
    ]
