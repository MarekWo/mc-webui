/**
 * Devices screen (R13): paired app tokens, pairing QR, owner password,
 * viewer_can_send. Talks only to /api/v1/auth/*.
 */
(function () {
    'use strict';

    const $ = (id) => document.getElementById(id);
    let pollTimer = null;
    let countdownTimer = null;

    function esc(s) {
        return String(s == null ? '' : s).replace(/[&<>"']/g, (c) => (
            { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
    }

    function status(message, kind) {
        const el = $('devicesStatus');
        el.className = 'alert alert-' + (kind || 'info');
        el.textContent = message;
        clearTimeout(status._t);
        status._t = setTimeout(() => el.classList.add('d-none'), 5000);
    }

    async function api(method, url, body) {
        const resp = await fetch(url, {
            method: method,
            headers: body ? { 'Content-Type': 'application/json' } : {},
            body: body ? JSON.stringify(body) : undefined,
        });
        let data = {};
        try { data = await resp.json(); } catch (e) { /* empty */ }
        if (!resp.ok) {
            const err = (data && data.error && (data.error.message || data.error)) || resp.status;
            throw new Error(typeof err === 'string' ? err : String(resp.status));
        }
        return data;
    }

    function when(ts) {
        if (!ts) return t('common.never');
        return new Date(ts * 1000).toLocaleString();
    }

    async function loadDevices() {
        const body = $('devicesBody');
        try {
            const data = await api('GET', '/api/v1/auth/devices');
            if (!data.devices.length) {
                body.innerHTML = `<tr><td colspan="4" class="text-muted">${esc(t('devices.none'))}</td></tr>`;
                return;
            }
            body.innerHTML = data.devices.map((d) => `
                <tr data-id="${d.id}">
                    <td><span class="dev-name">${esc(d.name)}</span>
                        <small class="d-block text-muted">${esc(d.paired_via === 'code' ? t('devices.via_code') : d.paired_via === 'demo' ? t('devices.via_demo') : t('devices.via_password'))}</small></td>
                    <td><select class="form-select form-select-sm dev-role" style="max-width: 9rem"${d.paired_via === 'demo' ? ' disabled' : ''}>
                        <option value="owner"${d.role === 'owner' ? ' selected' : ''}>${esc(t('devices.role_owner'))}</option>
                        <option value="viewer"${d.role === 'viewer' ? ' selected' : ''}>${esc(t('devices.role_viewer'))}</option>
                    </select></td>
                    <td class="small">${esc(when(d.last_seen_at))}</td>
                    <td class="text-end text-nowrap">
                        <button type="button" class="btn btn-outline-secondary btn-sm dev-rename" title="${esc(t('common.edit'))}"><i class="bi bi-pencil"></i></button>
                        <button type="button" class="btn btn-outline-danger btn-sm dev-revoke">${esc(t('devices.revoke'))}</button>
                    </td>
                </tr>`).join('');
        } catch (e) {
            body.innerHTML = `<tr><td colspan="4" class="text-danger">${esc(t('common.load_failed'))}: ${esc(e.message)}</td></tr>`;
        }
    }

    $('devicesBody').addEventListener('click', async (event) => {
        const row = event.target.closest('tr[data-id]');
        if (!row) return;
        const id = row.dataset.id;
        if (event.target.closest('.dev-revoke')) {
            if (!confirm(t('devices.confirm_revoke'))) return;
            try { await api('DELETE', `/api/v1/auth/devices/${id}`); loadDevices(); }
            catch (e) { status(e.message, 'danger'); }
        } else if (event.target.closest('.dev-rename')) {
            const current = row.querySelector('.dev-name').textContent;
            const name = prompt(t('devices.device_name'), current);
            if (!name || name === current) return;
            try { await api('PATCH', `/api/v1/auth/devices/${id}`, { name: name }); loadDevices(); }
            catch (e) { status(e.message, 'danger'); }
        }
    });

    $('devicesBody').addEventListener('change', async (event) => {
        const select = event.target.closest('.dev-role');
        if (!select) return;
        const id = select.closest('tr').dataset.id;
        try { await api('PATCH', `/api/v1/auth/devices/${id}`, { role: select.value }); status(t('devices.saved'), 'success'); }
        catch (e) { status(e.message, 'danger'); loadDevices(); }
    });

    $('revokeAllBtn').addEventListener('click', async () => {
        if (!confirm(t('devices.confirm_revoke_all'))) return;
        try { await api('POST', '/api/v1/auth/devices/revoke-all'); loadDevices(); }
        catch (e) { status(e.message, 'danger'); }
    });

    // ---------------------------------------------------------------- pairing

    function stopPairing() {
        clearInterval(pollTimer);
        clearInterval(countdownTimer);
        pollTimer = countdownTimer = null;
        $('pairResult').classList.add('d-none');
        $('pairForm').classList.remove('d-none');
    }

    $('pairBtn').addEventListener('click', () => {
        $('pairPanel').classList.toggle('d-none');
        stopPairing();
    });

    $('pairCreateBtn').addEventListener('click', async () => {
        try {
            const issued = await api('POST', '/api/v1/auth/pairing-codes',
                                     { role: $('pairRole').value, device_name: $('pairName').value });
            $('pairQr').src = issued.qr_png;
            $('pairCode').textContent = issued.code;
            $('pairForm').classList.add('d-none');
            $('pairResult').classList.remove('d-none');
            const tick = () => {
                const left = Math.max(0, issued.expires_at - Math.floor(Date.now() / 1000));
                $('pairCountdown').textContent = t('devices.expires_in', { seconds: left });
                if (left <= 0) { stopPairing(); status(t('devices.code_expired'), 'warning'); }
            };
            tick();
            countdownTimer = setInterval(tick, 1000);
            pollTimer = setInterval(async () => {
                try {
                    const st = (await api('GET', '/api/v1/auth/pairing-codes/current')).pairing;
                    if (st && st.state === 'used') {
                        stopPairing();
                        $('pairPanel').classList.add('d-none');
                        status(t('devices.paired_ok'), 'success');
                        loadDevices();
                    }
                } catch (e) { /* keep polling */ }
            }, 2000);
        } catch (e) {
            status(e.message, 'danger');
        }
    });

    $('pairCancelBtn').addEventListener('click', async () => {
        stopPairing();
        try { await api('DELETE', '/api/v1/auth/pairing-codes/current'); } catch (e) { /* ignore */ }
    });

    // ---------------------------------------------------------------- password and settings

    $('passwordForm').addEventListener('submit', async (event) => {
        event.preventDefault();
        try {
            const r = await api('PUT', '/api/v1/auth/password',
                                { current: $('pwCurrent').value, new: $('pwNew').value });
            $('pwCurrent').value = $('pwNew').value = '';
            status(t('devices.password_changed', { count: r.sessions_ended }), 'success');
        } catch (e) {
            status(e.message, 'danger');
        }
    });

    async function loadSettings() {
        try {
            const s = await api('GET', '/api/v1/auth/settings');
            $('viewerCanSend').checked = !!s.viewer_can_send || !!s.demo;
            $('viewerCanSend').disabled = !!s.demo;
            if (s.demo) $('viewerCanSendHint').textContent = t('devices.viewer_can_send_demo');
            if (s.password_managed_by_env) {
                $('passwordForm').querySelectorAll('input, button').forEach((el) => { el.disabled = true; });
                $('passwordForm').querySelector('.form-text').textContent = t('devices.password_env');
            }
        } catch (e) { /* shown by the device list */ }
    }

    $('viewerCanSend').addEventListener('change', async (event) => {
        try { await api('PUT', '/api/v1/auth/settings', { viewer_can_send: event.target.checked }); }
        catch (e) { status(e.message, 'danger'); loadSettings(); }
    });

    $('logoutOthersBtn').addEventListener('click', async () => {
        try {
            const r = await api('POST', '/api/v1/auth/sessions/logout-others');
            status(t('devices.logged_out_others', { count: r.ended }), 'success');
        } catch (e) { status(e.message, 'danger'); }
    });

    loadDevices();
    loadSettings();
})();
