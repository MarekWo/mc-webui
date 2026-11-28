"""R9: the parts of ContactsService and ChannelsService that came from app/meshcore/cli.py."""
from tests.fakes import contact

KEY = 'cd' * 32


def test_resolve_recipient(device, db):
    device.mc.add(contact(KEY, 'Kosu'))
    svc = device.dm.contacts
    assert svc.resolve_recipient('Kosu') == KEY
    assert svc.resolve_recipient(KEY[:12]) == KEY[:12]          # a prefix goes through as is
    db.upsert_contact('ef' * 32, 'Cached', source='advert')
    assert svc.resolve_recipient('Cached') == 'ef' * 32
    assert svc.resolve_recipient('nobody') == 'nobody'


def test_delete_by_name_and_unknown(device, db):
    device.mc.add(contact(KEY, 'Kosu'))
    db.upsert_contact(KEY, 'Kosu', source='device')
    assert device.dm.contacts.delete_by_selector('Kosu') == {'success': True, 'message': 'Contact deleted'}
    assert [c.args for c in device.commands.called('remove_contact')] == [(KEY,)]
    assert device.dm.contacts.delete_by_selector('ghost') == {
        'success': False, 'error': 'Contact not found: ghost'}
    assert device.dm.contacts.delete_by_selector('  ')['error'] == 'Contact selector is required'


def test_manual_add_is_persisted_only_on_success(device, db):
    assert device.dm.contacts.set_manual_add(True)['success']
    assert device.dm.contacts.manual_add_setting() is True
    device.dm._connected = False
    assert device.dm.contacts.set_manual_add(False)['success'] is False
    assert device.dm.contacts.manual_add_setting() is True


def test_channel_slot_zero_cannot_be_removed(device, db):
    from app.services.channels import ChannelsService
    svc = ChannelsService(device.dm, lambda: db)
    assert svc.remove(0) == {'success': False, 'error': 'Cannot remove Public channel (channel 0)'}
