"""The connected radio as the operations of /api/v1 change it (G5).

Flask-free. Every command goes only to the radio the request saw
(``Expected``, checked under the send lock right before it), every reply is
checked. A setting is judged by what the radio reports afterwards: a reply
names no command, so an OK or an error may be another command's, and a reply
may be lost. Where nothing can be read back the reply decides.

The 2.x forms are in device.py and clock.py.
"""
import logging
import time
from concurrent.futures import TimeoutError as FuturesTimeoutError
from typing import Callable, Dict, List, Optional

from app.domain.device import (LOCATION_POLICIES, TELEMETRY_FIELDS, TELEMETRY_MODES,
                               kept_device_info, scaled, signed_dbm)
from app.radio.commands import (NotConnected, RadioError, RadioRejected, RadioTimeout,
                                _event_failed, failure_kind)
from app.services.channels import _checked
from app.services.clock import DRIFT_THRESHOLD_SEC
from app.services.sends import Expected, RadioChanged, db_path, live_radio

logger = logging.getLogger(__name__)

READ_TIMEOUT = 5
WRITE_TIMEOUT = 10
MAX_CLOCK = 2 ** 32 - 1

# Error codes of a field that was not applied
CODES = ((NotConnected, 'not_connected'), (RadioChanged, 'radio_changed'),
         (RadioTimeout, 'radio_timeout'), (RadioRejected, 'radio_rejected'))


def _code(failure: Optional[BaseException]) -> str:
    for cls, code in CODES:
        if isinstance(failure, cls):
            return code
    return 'not_stored' if failure is None else 'failed'


class DeviceAdmin:

    def __init__(self, radio, db):
        self._radio = radio
        self._db = db   # callable -> Database

    # -- the radio the request saw -------------------------------------------------

    def _expect(self, expect: Optional[Expected]) -> Expected:
        if expect is not None:
            return expect
        return Expected(radio=live_radio(self._radio), db_path=db_path(self._db()))

    def _guard(self, expect: Expected):
        """The connection to the radio the request saw, or raise."""
        mc = getattr(self._radio, 'mc', None)
        if mc is None or not getattr(self._radio, 'is_connected', False):
            raise NotConnected('the radio is not connected')
        refused = expect.refusal(self._radio, mc, self._db())
        if refused is None:
            return mc
        if refused['error_kind'] == 'not_connected':
            raise NotConnected('the radio is not connected')
        raise RadioChanged('the radio changed meanwhile: nothing was sent')

    def _execute(self, coro, timeout: float):
        try:
            return _checked(self._radio.execute(coro, timeout=timeout))
        except RadioError:
            raise
        except FuturesTimeoutError:
            raise RadioTimeout('no answer from the radio', timeout=timeout) from None

    def _command(self, expect: Expected, make: Callable, timeout: float = WRITE_TIMEOUT,
                 fields: Optional[Dict] = None):
        """``fields``: the settings it changes, remembered before the next write."""
        with self._radio._send_lock:
            mc = self._guard(expect)
            event = self._execute(make(mc.commands), timeout)
            if fields:
                self._remember(fields, fields, expect)
            return event

    def _self_info(self, mc, expect: Expected) -> Dict:
        """SELF_INFO of that radio, and what is stored of it in step. Not asked
        for while the radio sends its contacts. Under the send lock."""
        if self._radio.device.download.running:
            raise RadioTimeout('the radio is sending its contacts')
        payload = getattr(self._execute(mc.commands.send_appstart(), READ_TIMEOUT), 'payload', None)
        key = str(payload.get('public_key') or '').lower() if isinstance(payload, dict) else ''
        if not key:
            raise RadioTimeout('no answer from the radio')
        if expect.radio and key != expect.radio:
            raise RadioChanged('another radio answered')
        self._radio.device.adopt(dict(payload))
        return dict(payload)

    def _known_self_info(self, mc, expect: Expected) -> Dict:
        """SELF_INFO to write some of back: read, or while the radio sends its
        contacts what it last said."""
        device = self._radio.device
        info = device.known_info(expect.radio) if device.download.running else {}
        if not info:
            info = self._self_info(mc, expect)
            self._guard(expect)
        return info

    def _wait(self, expect: Expected) -> None:
        """For the end of a contact list on its way: once per request, and
        before the send lock, which the sends of messages need."""
        self._guard(expect)
        self._radio.device.download.over()

    def _write_block(self, mc, changes: Dict, expect: Expected, info: Dict) -> None:
        self._radio.device.write_block(mc.commands, changes, expect.radio,
                                       lambda c: self._execute(c, WRITE_TIMEOUT), lambda: info)

    def _remember(self, fields: Dict, names, expect: Expected) -> None:
        self._radio.device.remember(
            self._merged({n: fields[n] for n in names if n in fields}), expect.radio)

    def _device_info(self, mc) -> Dict:
        event = self._execute(mc.commands.send_device_query(), READ_TIMEOUT)
        info = kept_device_info(getattr(event, 'payload', None))
        if info:
            self._radio.device.adopt_device_info(info)
        return info

    # -- settings -------------------------------------------------------------------

    def max_tx_power(self) -> Optional[int]:
        from app.services.device import stored_self_info
        info = self._radio.self_info or stored_self_info(self._db())
        value = info.get('max_tx_power')
        return signed_dbm(value) if isinstance(value, int) else None

    def check(self, fields: Dict) -> None:
        """What only this radio can tell; ValueError before anything is sent."""
        limit = self.max_tx_power()
        if 'tx_power' in fields and limit is not None and fields['tx_power'] > limit:
            raise ValueError(f'tx_power must be at most {limit} on this radio')

    def configure(self, fields: Dict, expect: Optional[Expected] = None) -> Dict:
        """Change settings one by one, the radio parameters last:
        {'fields': {field: {'status', 'error'?}}, 'name'}.

        A field that fails stops no other one, unless the radio is gone or
        another one: those left are not tried then. Nothing at all done
        raises. ``name`` is the one the radio kept, when it was asked to change.
        """
        expect = self._expect(expect)
        self.check(fields)
        if set(fields) - {'hash_size'}:
            self._wait(expect)
        failures: Dict[str, Optional[BaseException]] = {}
        kept: Dict[str, Optional[str]] = {}
        gone = None
        for names, step in self._steps(fields, expect, kept):
            failure = gone
            if gone is None:
                try:
                    step()
                except (NotConnected, RadioChanged) as e:
                    if not failures:
                        raise
                    gone = failure = e
                except RadioError as e:
                    failure = e
                except Exception as e:
                    logger.error(f"device.configure {', '.join(names)} failed: "
                                 f"{str(e) or type(e).__name__}")
                    failure = e
            failures.update(dict.fromkeys(names, failure))
        done = self._read_back(fields, failures, expect) if gone is None else {}
        if kept.get('name') is not None:
            done['name'] = kept['name'] == fields['name']
        applied = [n for n in failures if done.get(n, failures[n] is None)]
        return {'fields': {n: {'status': 'applied'} if n in applied else
                           {'status': 'failed', 'error': _code(failures[n])} for n in fields},
                'name': (kept.get('name') or self._radio.device_name) if 'name' in fields else None}

    def _steps(self, fields: Dict, expect: Expected, kept: Dict) -> List:
        steps = []
        if 'name' in fields:
            steps.append((('name',), lambda: self._rename(fields['name'], expect, kept)))
        place = tuple(n for n in ('lat', 'lon') if n in fields)
        if place:
            steps.append((place, lambda: self._move(fields, expect)))
        others = tuple(n for n in ('advert_location', 'telemetry', 'multi_acks') if n in fields)
        if others:
            steps.append((others, lambda: self._others(fields, expect)))
        if 'hash_size' in fields:
            steps.append((('hash_size',), lambda: self._command(
                expect, lambda c: c.set_path_hash_mode(fields['hash_size'] - 1),
                fields={'hash_size': fields['hash_size']})))
        if 'tx_power' in fields:
            # The library sends the value unsigned; the firmware reads one signed byte
            steps.append((('tx_power',), lambda: self._command(
                expect, lambda c: c.set_tx_power(fields['tx_power'] & 0xFF),
                fields={'tx_power': fields['tx_power']})))
        if 'radio' in fields:
            steps.append((('radio',), lambda: self._radio_params(fields['radio'], expect)))
        return steps

    def _rename(self, name: str, expect: Expected, kept: Dict) -> None:
        """As DeviceService.rename: a message in flight finishes under the name
        it went out with, and our copy is the name the radio reports."""
        failure, info = None, {}
        with self._radio._send_lock:
            mc = self._guard(expect)
            try:
                self._execute(mc.commands.set_name(name), WRITE_TIMEOUT)
            except NotConnected:
                raise
            except RadioError as e:
                failure = e
            try:
                info = self._self_info(mc, expect)
            except RadioChanged:
                raise
            except RadioError as e:
                logger.debug('Name not read back: %s', e)
            reported = info.get('name')
            if reported or failure is None:
                self._guard(expect)
                kept['name'] = reported or name
        if kept.get('name'):
            if not self._radio.device.name_adopted(kept['name'], info, expect.radio):
                kept.pop('name')
                raise RadioChanged('another radio is there now')
            if not info:
                self._radio.device.remember({'name': kept['name']}, expect.radio)
        if failure is not None and kept.get('name') != name:
            raise failure

    def _move(self, fields: Dict, expect: Expected) -> None:
        """The radio takes both coordinates at once: one that is not given is
        read first, never guessed."""
        with self._radio._send_lock:
            mc = self._guard(expect)
            lat, lon = fields.get('lat'), fields.get('lon')
            if lat is None or lon is None:
                info = self._known_self_info(mc, expect)
                lat = info.get('adv_lat') if lat is None else lat
                lon = info.get('adv_lon') if lon is None else lon
                if lat is None or lon is None:
                    raise RadioTimeout('the radio did not say where it is')
            self._execute(mc.commands.set_coords(scaled(lat, 10 ** 6), scaled(lon, 10 ** 6)),
                          WRITE_TIMEOUT)
            self._remember(fields, ('lat', 'lon'), expect)

    def _others(self, fields: Dict, expect: Expected) -> None:
        """Location policy, telemetry and extra ACKs are one command that sets
        them all (and manual approval): what is not given is read first."""
        with self._radio._send_lock:
            mc = self._guard(expect)
            info = self._known_self_info(mc, expect)
            names = ('advert_location', 'telemetry', 'multi_acks')
            self._write_block(mc, self._merged({n: fields[n] for n in names if n in fields}),
                              expect, info)

    def set_manual_approval(self, enabled: bool, expect: Optional[Expected] = None) -> None:
        """New contacts wait for approval: one of the parameters of _others."""
        expect = self._expect(expect)
        self._wait(expect)
        failure, reported = None, None
        with self._radio._send_lock:
            mc = self._guard(expect)
            info = self._known_self_info(mc, expect)
            try:
                self._write_block(mc, {'manual_add_contacts': enabled}, expect, info)
            except KeyError:
                raise RadioRejected('the firmware does not have this setting') from None
            except NotConnected:
                raise
            except RadioError as e:
                failure = e
            try:
                reported = self._self_info(mc, expect).get('manual_add_contacts')
            except RadioChanged:
                raise
            except RadioError as e:
                logger.debug('Manual approval not read back: %s', e)
        if reported is None:
            if failure is not None:
                # It may have it or not: what is stored follows the next SELF_INFO
                self._radio.contacts.manual_add_unknown(expect.radio)
                raise failure
        elif bool(reported) != enabled:
            raise failure or RadioRejected('the radio did not take the setting')

    def _radio_params(self, radio: Dict, expect: Expected) -> None:
        """In effect at once (no reboot). The command also sets client repeat,
        off when it is left out: unless told otherwise, what the radio has is
        sent along. When it does not say, nothing is sent."""
        with self._radio._send_lock:
            mc = self._guard(expect)
            repeat = radio.get('repeat')
            if repeat is None:
                repeat = self._has_repeat(mc)
                self._guard(expect)
            args = (scaled(radio['freq'], 1000), scaled(radio['bw'], 1000), radio['sf'],
                    radio['cr'])
            make = mc.commands.set_radio(*args, repeat=1) if repeat else \
                mc.commands.set_radio(*args)
            self._execute(make, WRITE_TIMEOUT)
            self._remember({'radio': radio}, ('radio',), expect)

    def _has_repeat(self, mc) -> bool:
        """Client repeat, as DEVICE_INFO says (firmware without it has none)."""
        failure = None
        for _ in range(2):
            try:
                info = self._device_info(mc)
            except NotConnected:
                raise
            except RadioError as e:
                failure = e
                continue
            if info:
                return bool(info.get('repeat'))
        raise failure or RadioTimeout('the radio did not say whether client repeat is on')

    @staticmethod
    def _merged(fields: Dict) -> Dict:
        """``fields`` as SELF_INFO names and encodes them."""
        out = {}
        for ours, theirs in (('name', 'name'), ('lat', 'adv_lat'), ('lon', 'adv_lon'),
                             ('tx_power', 'tx_power')):
            if ours in fields:
                out[theirs] = fields[ours]
        if 'advert_location' in fields:
            out['adv_loc_policy'] = LOCATION_POLICIES.index(fields['advert_location'])
        for name, mode in (fields.get('telemetry') or {}).items():
            out[TELEMETRY_FIELDS[name]] = TELEMETRY_MODES.index(mode)
        if 'multi_acks' in fields:
            out['multi_acks'] = int(fields['multi_acks'])
        if 'radio' in fields:
            out.update({f'radio_{k}': v for k, v in fields['radio'].items() if k != 'repeat'})
        if 'hash_size' in fields:
            out['path_hash_mode'] = fields['hash_size'] - 1
        return out

    def _read_back(self, fields: Dict, failures: Dict, expect: Expected) -> Dict:
        """{field: the radio has it} for what could be read."""
        done: Dict[str, bool] = {}
        if set(failures) - {'name', 'hash_size'}:
            try:
                with self._radio._send_lock:
                    info = self._self_info(self._guard(expect), expect)
            except (RadioError, RadioChanged) as e:
                logger.debug('Settings not read back: %s', e)
            else:
                info['tx_power'] = signed_dbm(info.get('tx_power'))
                for name in failures:
                    want = self._merged({name: fields[name]})
                    if name not in ('name', 'hash_size') and all(k in info for k in want):
                        done[name] = all(_same(k, v, info[k]) for k, v in want.items())
        repeat = fields['radio'].get('repeat') if 'radio' in failures else None
        if 'hash_size' in failures or repeat is not None:
            try:
                with self._radio._send_lock:
                    info = self._device_info(self._guard(expect))
            except (RadioError, RadioChanged) as e:
                logger.debug('Hash size and client repeat not read back: %s', e)
                info = {}
            if 'hash_size' in failures and 'path_hash_mode' in info:
                done['hash_size'] = info['path_hash_mode'] == fields['hash_size'] - 1
            if repeat is not None and info:
                done['radio'] = done.get('radio', failures['radio'] is None) \
                    and bool(info.get('repeat')) == repeat
        return done

    # -- actions --------------------------------------------------------------------

    def advert(self, flood: bool, expect: Optional[Expected] = None) -> Dict:
        self._command(self._expect(expect), lambda c: c.send_advert(flood=flood))
        return {'sent': True, 'flood': flood}

    def reboot(self, expect: Optional[Expected] = None) -> Dict:
        """The firmware never answers: done means the command was written."""
        try:
            with self._radio._send_lock:
                mc = self._guard(self._expect(expect))
                event = self._radio.execute(mc.commands.reboot(), timeout=READ_TIMEOUT)
        except FuturesTimeoutError:
            raise RadioTimeout('the command could not be written', timeout=READ_TIMEOUT) from None
        if _event_failed(event) and failure_kind(event) == 'device':
            _checked(event)
        return {'rebooting': True}

    def time(self, expect: Optional[Expected] = None) -> Dict:
        """Both clocks (unix seconds); offset: the radio ahead of the server."""
        return self._clocks(self._expect(expect))

    def _clocks(self, expect: Expected) -> Dict:
        event = self._command(expect, lambda c: c.get_time(), READ_TIMEOUT)
        value = (getattr(event, 'payload', None) or {}).get('time')
        if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
            raise RadioTimeout('the radio did not tell the time')
        server = int(time.time())
        return {'radio_time': value, 'server_time': server, 'offset': value - server}

    def sync_clock(self, expect: Optional[Expected] = None) -> Dict:
        """Set the radio to the time of the server. Its clock only goes
        forward: one that is ahead stays so ('ahead', nothing is sent;
        ClockService.sync_once says why a reboot rarely helps). 'set', or
        'in_sync' when there is nothing to do."""
        expect = self._expect(expect)
        before = self._clocks(expect)
        if before['offset'] >= 0:
            outcome = 'ahead' if before['offset'] > DRIFT_THRESHOLD_SEC else 'in_sync'
            return {**before, 'outcome': outcome}
        now = min(int(time.time()), MAX_CLOCK)
        failure = None
        try:
            self._command(expect, lambda c: c.set_time(now))
        except (NotConnected, RadioChanged):
            raise
        except RadioError as e:
            failure = e
        try:
            after = self._clocks(expect)
        except RadioChanged:
            raise
        except RadioError:
            if failure is not None:
                raise failure
            return {**before, 'outcome': 'set'}
        if after['radio_time'] < now:
            raise failure or RadioRejected('the radio did not take the time')
        return {**after, 'outcome': 'set'}

    # -- statistics -------------------------------------------------------------------

    def refresh_stats(self, expect: Optional[Expected] = None) -> Dict:
        """Read battery, storage and counters. A part the firmware does not
        have stays empty; no part at all raises."""
        expect = self._expect(expect)
        parts, failure = {}, None
        for part, command in (('core', 'get_stats_core'), ('radio', 'get_stats_radio'),
                              ('packets', 'get_stats_packets'), ('battery', 'get_bat')):
            try:
                event = self._command(expect, lambda c, name=command: getattr(c, name)(),
                                      READ_TIMEOUT)
            except NotConnected:
                raise
            except RadioError as e:
                failure = e
                continue
            payload = getattr(event, 'payload', None)
            if isinstance(payload, dict) and payload:
                parts[part] = dict(payload)
        device = self._radio.device
        if not parts:
            device.consecutive_stats_failures += 1
            raise failure or RadioTimeout('no answer from the radio')
        device.consecutive_stats_failures = 0
        self._guard(expect)
        device.keep_stats(parts)
        return parts


def _same(key: str, want, got) -> bool:
    if isinstance(want, float):
        # Degrees are kept as 1e-6 integers, MHz and kHz as float32 and 1e-3 integers
        slack = 2.5e-6 if key.startswith('adv_') else 1.5e-3
        try:
            return abs(float(got) - want) <= slack
        except (TypeError, ValueError):
            return False
    if key == 'multi_acks':
        return bool(got) == bool(want)
    return got == want
