/**
 * Contact cleanup on the Contact Management page (T30).
 *
 * Preview and delete go through /api/v1/contacts/cleanup, the same as mc-app:
 * the server picks and explains, the user ticks, and exactly the ticked keys
 * are deleted. The nightly job keeps its own copy of the filters
 * (/api/contacts/cleanup-settings): editing the form for a one-off cleanup
 * must not change what goes at night.
 */
window.ContactCleanup = (function () {
    'use strict';

    const $ = (id) => document.getElementById(id);
    const TYPES = { 1: 'COM', 2: 'REP', 3: 'ROOM', 4: 'SENS' };
    const PAGE = 200;               // rows drawn at a time; a preview may hold thousands
    const POLL_MS = 700;

    const ERRORS = {
        no_filter: 'contacts.cleanup.err_no_filter',
        exclusive: 'contacts.cleanup.err_exclusive',
        required: 'contacts.cleanup.err_need_days',
        own_position_unknown: 'contacts.cleanup.err_no_position',
        too_many_operations: 'contacts.cleanup.err_running',
        not_connected: 'contacts.cleanup.err_not_connected',
    };
    const SCOPES = {
        device: 'contacts.cleanup.scope_device',
        cache: 'contacts.cleanup.scope_cache',
        all: 'contacts.cleanup.scope_all',
    };
    const SCOPE_HINTS = {
        device: 'contacts.cleanup.scope_device_hint',
        cache: 'contacts.cleanup.scope_cache_hint',
        all: 'contacts.cleanup.scope_all_hint',
    };
    // Why a contact is kept back, and what else may stop one from being deleted
    const KEPT = {
        protected: 'contacts.cleanup.kept.protected',
        favourite: 'contacts.cleanup.kept.favourite',
        direct_messages: 'contacts.cleanup.kept.direct_messages',
        own_paths: 'contacts.cleanup.kept.own_paths',
        my_repeater: 'contacts.cleanup.kept.my_repeater',
        saved_path: 'contacts.cleanup.kept.saved_path',
        room: 'contacts.cleanup.kept.room',
        blocked: 'contacts.cleanup.kept.blocked',
    };
    const OUTCOMES = {
        failed: 'contacts.cleanup.outcome.failed',
        not_connected: 'contacts.cleanup.outcome.not_connected',
        not_found: 'contacts.cleanup.outcome.not_found',
        not_on_device: 'contacts.cleanup.outcome.not_on_device',
        on_device: 'contacts.cleanup.outcome.on_device',
        radio_changed: 'contacts.cleanup.outcome.radio_changed',
        radio_rejected: 'contacts.cleanup.outcome.radio_rejected',
        radio_timeout: 'contacts.cleanup.outcome.radio_timeout',
    };

    let settings = null;            // the nightly job as the server has it
    let timezone = 'local';
    let preview = null;             // {scope, filters, contacts}
    let ticked = new Set();
    let shown = 0;
    let running = null;             // id of the delete under way
    let onDone = () => {};

    async function send(method, url, body) {
        const resp = await fetch(url, {
            method: method,
            headers: body ? { 'Content-Type': 'application/json' } : {},
            body: body ? JSON.stringify(body) : undefined,
        });
        let data = {};
        try { data = await resp.json(); } catch (e) { /* not JSON: the status says enough */ }
        if (!resp.ok) {
            const v1 = data.error && typeof data.error === 'object' ? data.error : data;
            const err = new Error(v1.message || (typeof data.error === 'string' && data.error) || `HTTP ${resp.status}`);
            err.code = v1.code;
            err.reason = v1.reason;
            err.status = resp.status;
            throw err;
        }
        return data;
    }

    function explain(err) {
        const known = ERRORS[err.reason || err.code];
        return known ? t(known) : err.message || t('common.unknown_error');
    }

    // -- the form --------------------------------------------------------------

    function collect() {
        const filters = {};
        const text = (id, name) => { const v = $(id).value.trim(); if (v) filters[name] = v; };
        const number = (id, name) => { const v = $(id).value.trim(); if (v) filters[name] = Number(v); };
        text('cleanupNameFilter', 'name_contains');
        text('cleanupNameExcludes', 'name_excludes');
        filters.types = Array.from(document.querySelectorAll('.cleanup-type-filter:checked'))
            .map((cb) => parseInt(cb.value, 10));
        number('cleanupDays', 'not_heard_days');
        number('cleanupKm', 'farther_than_km');
        if ($('cleanupNoPosition').checked) filters.no_position = true;
        if ($('cleanupOneDay').checked) filters.heard_one_day = true;
        if ($('cleanupSameName').checked) filters.same_name = true;
        return { scope: $('cleanupScope').value, filters: filters };
    }

    /** Refuses what the browser can tell; the server checks everything again. */
    function valid(form) {
        if (!form.filters.types.length) {
            showToast(t('contacts.toast.need_type'), 'warning');
            return false;
        }
        for (const id of ['cleanupDays', 'cleanupKm']) {
            if (!$(id).checkValidity()) { $(id).reportValidity(); return false; }
        }
        return true;
    }

    function fill(scope, filters) {
        $('cleanupScope').value = scope;
        $('cleanupNameFilter').value = filters.name_contains || '';
        $('cleanupNameExcludes').value = filters.name_excludes || '';
        $('cleanupDays').value = filters.not_heard_days || '';
        $('cleanupKm').value = filters.farther_than_km || '';
        $('cleanupNoPosition').checked = !!filters.no_position;
        $('cleanupOneDay').checked = !!filters.heard_one_day;
        $('cleanupSameName').checked = !!filters.same_name;
        const types = filters.types || [1, 2, 3, 4];
        document.querySelectorAll('.cleanup-type-filter').forEach((cb) => {
            cb.checked = types.includes(parseInt(cb.value, 10));
        });
        formChanged();
    }

    /** The scope and the filters in words. */
    function describe(scope, filters) {
        const say = {
            name_contains: () => t('contacts.cleanup.said.name_contains', { text: filters.name_contains }),
            name_excludes: () => t('contacts.cleanup.said.name_excludes', { text: filters.name_excludes }),
            types: () => filters.types.length < 4 && filters.types.map((x) => TYPES[x]).join(', '),
            not_heard_days: () => tn('contacts.cleanup.said.not_heard', filters.not_heard_days),
            farther_than_km: () => t('contacts.cleanup.said.farther', { km: filters.farther_than_km }),
            no_position: () => t('contacts.cleanup.said.no_position'),
            heard_one_day: () => t('contacts.cleanup.said.one_day'),
            same_name: () => t('contacts.cleanup.said.same_name'),
        };
        const parts = Object.keys(say).filter((k) => filters[k]).map((k) => say[k]()).filter(Boolean);
        return [t(SCOPES[scope]), ...parts].join(' · ');
    }

    function same(a, b) {
        const plain = (f) => JSON.stringify(Object.keys(f.filters).sort()
            .map((k) => [k, k === 'types' ? [...f.filters[k]].sort() : f.filters[k]]));
        return a.scope === b.scope && plain(a) === plain(b);
    }

    function formChanged() {
        $('cleanupScopeHint').textContent = t(SCOPE_HINTS[$('cleanupScope').value]);
        const differs = settings && settings.enabled
            && !same(collect(), { scope: settings.scope, filters: settings.filters });
        $('cleanupSaveNightly').classList.toggle('d-none', !differs);
    }

    // -- the nightly job ---------------------------------------------------------

    function showSettings() {
        const status = $('autoCleanupStatusText');
        const time = String(settings.hour).padStart(2, '0') + ':00';
        $('autoCleanupSwitch').checked = settings.enabled;
        $('cleanupHour').value = settings.hour;
        $('cleanupHour').disabled = !settings.enabled;
        $('cleanupTimezoneLabel').textContent = `(${timezone})`;
        status.textContent = settings.enabled
            ? t('contacts.cleanup.auto_enabled', { time: time, tz: timezone }) : t('common.disabled');
        status.classList.toggle('text-success', settings.enabled);
        $('cleanupPaused').classList.toggle('d-none', !settings.paused);
        $('cleanupNightly').classList.toggle('d-none', !settings.enabled);
        $('cleanupNightlyFilters').textContent = t('contacts.cleanup.nightly_filters',
            { filters: describe(settings.scope, settings.filters) });
        formChanged();
    }

    async function loadSettings() {
        try {
            const data = await send('GET', '/api/contacts/cleanup-settings');
            settings = data.settings;
            timezone = data.timezone || 'local';
            fill(settings.scope, settings.filters);
            showSettings();
        } catch (err) {
            console.error('Cleanup settings not loaded:', err);
            $('autoCleanupStatusText').textContent = t('contacts.toast.settings_load_error');
        }
        $('autoCleanupSwitch').disabled = !settings;
    }

    async function saveSettings(change) {
        $('autoCleanupStatusText').textContent = t('common.saving');
        try {
            const data = await send('POST', '/api/contacts/cleanup-settings', change);
            settings = data.settings;
            timezone = data.timezone || timezone;
        } catch (err) {
            console.error('Cleanup settings not saved:', err);
            showToast(t('contacts.toast.settings_save_failed', { error: explain(err) }), 'danger');
        }
        showSettings();                 // what the server has, also after a failure
    }

    function toggleNightly(event) {
        if (!event.target.checked) return saveSettings({ enabled: false });
        const form = collect();
        if (!valid(form)) { event.target.checked = false; return undefined; }
        return saveSettings({ enabled: true, ...form });
    }

    function saveNightlyFilters() {
        const form = collect();
        if (valid(form)) saveSettings(form);
    }

    // -- preview -----------------------------------------------------------------

    async function openPreview() {
        const form = collect();
        if (!valid(form)) return;
        const btn = $('cleanupPreviewBtn');
        const label = btn.innerHTML;
        btn.disabled = true;
        btn.innerHTML = `<i class="bi bi-hourglass-split"></i> ${tHtml('common.loading')}`;
        try {
            const data = await send('POST', '/api/v1/contacts/cleanup/preview', form);
            if (!data.total && !data.kept_back.total) {
                showToast(t('contacts.toast.no_match'), 'info');
                return;
            }
            preview = { ...form, contacts: data.contacts };
            ticked = new Set(data.contacts.map((c) => c.public_key));
            drawPreview(data.kept_back);
            bootstrap.Modal.getOrCreateInstance($('cleanupModal')).show();
        } catch (err) {
            console.error('Cleanup preview failed:', err);
            showToast(t('contacts.toast.preview_failed', { error: explain(err) }), 'danger');
        } finally {
            btn.disabled = false;
            btn.innerHTML = label;
        }
    }

    function drawPreview(kept) {
        pane('preview');
        $('cleanupFound').textContent = tn('contacts.cleanup.found', preview.contacts.length);
        $('cleanupCriteria').textContent = describe(preview.scope, preview.filters);
        const why = Object.keys(kept.reasons).filter((k) => kept.reasons[k])
            .map((k) => `${t(KEPT[k] || k)}: ${kept.reasons[k]}`).join(', ');
        $('cleanupKept').textContent = tn('contacts.cleanup.kept_back', kept.total, { why: why });
        $('cleanupKept').classList.toggle('d-none', !kept.total);
        $('cleanupContactList').textContent = '';
        shown = 0;
        drawMore();
        tickedChanged();
    }

    function drawMore() {
        const list = $('cleanupContactList');
        const now = Date.now() / 1000;
        preview.contacts.slice(shown, shown + PAGE).forEach((c) => {
            const row = document.createElement('label');
            row.className = 'list-group-item d-flex gap-2 align-items-start';
            const box = document.createElement('input');
            box.type = 'checkbox';
            box.className = 'form-check-input flex-shrink-0 mt-1';
            box.checked = ticked.has(c.public_key);
            box.dataset.key = c.public_key;
            const facts = [c.last_seen
                ? t('contacts.cleanup.row.last_seen', { time: formatRelativeTime(c.last_seen) })
                : t('contacts.cleanup.row.never_seen')];
            if (c.distance_km !== null) facts.push(t('contacts.cleanup.row.distance', { km: Math.round(c.distance_km) }));
            if (c.newer && c.newer.last_seen <= now) {
                facts.push(t('contacts.cleanup.row.newer', { key: c.newer.public_key.slice(0, 8),
                    time: formatRelativeTime(c.newer.last_seen) }));
            }
            if (c.on_device && preview.scope === 'all') facts.push(t('contacts.cleanup.row.on_device'));
            if (c.ignored) facts.push(t('contacts.cleanup.row.ignored'));
            const text = document.createElement('div');
            text.style.minWidth = '0';
            text.innerHTML = `<div class="text-break"><strong>${escapeHtml(c.name || c.public_key.slice(0, 12))}</strong>
                <span class="badge bg-secondary">${escapeHtml(TYPES[c.type] || '?')}</span>
                <small class="text-muted font-monospace">${escapeHtml(c.public_key.slice(0, 8))}</small></div>
                <small class="text-muted">${escapeHtml(facts.join(' · '))}</small>`;
            row.append(box, text);
            list.appendChild(row);
        });
        shown = Math.min(shown + PAGE, preview.contacts.length);
        const left = preview.contacts.length - shown;
        $('cleanupMore').classList.toggle('d-none', !left);
        $('cleanupMore').textContent = t('contacts.cleanup.more', { count: left });
    }

    function tickAll(on) {
        ticked = new Set(on ? preview.contacts.map((c) => c.public_key) : []);
        $('cleanupContactList').querySelectorAll('input').forEach((box) => { box.checked = on; });
        tickedChanged();
    }

    function tickedChanged() {
        const btn = $('confirmCleanupBtn');
        btn.disabled = !ticked.size;
        btn.innerHTML = `<i class="bi bi-trash"></i> ${tHtml('contacts.cleanup.delete_btn', { count: ticked.size })}`;
        const chosen = preview.contacts.filter((c) => ticked.has(c.public_key));
        const repeaters = chosen.filter((c) => c.type === 2).length;
        const ignored = chosen.filter((c) => c.ignored).length;
        const forget = preview.scope !== 'device';
        const box = $('cleanupWarnings');
        box.textContent = '';
        const say = (kind, text) => {
            const el = document.createElement('div');
            el.className = `alert alert-${kind} py-2 small mb-2`;
            el.textContent = text;
            box.appendChild(el);
        };
        if (!chosen.length) return;
        if (forget && repeaters) say('warning', tn('contacts.cleanup.warn_repeaters', repeaters));
        if (forget && ignored) say('warning', tn('contacts.cleanup.warn_ignored', ignored));
        say('info', t(forget ? 'contacts.cleanup.warn_forget' : 'contacts.cleanup.warn_device'));
    }

    // -- delete ------------------------------------------------------------------

    function pane(name) {
        $('cleanupPreviewPane').classList.toggle('d-none', name !== 'preview');
        $('cleanupProgressPane').classList.toggle('d-none', name === 'preview');
        $('confirmCleanupBtn').classList.toggle('d-none', name !== 'preview');
        $('cleanupCancelBtn').classList.toggle('d-none', name !== 'running');
        $('cleanupProgressHint').classList.toggle('d-none', name !== 'running');
        $('cleanupCancelBtn').disabled = false;
        if (name === 'running') $('cleanupFailures').textContent = '';
    }

    function drawProgress(p) {
        const total = (p && p.total) || ticked.size;
        const done = (p && p.done) || 0;
        $('cleanupProgressText').textContent = p && p.phase === 'delete'
            ? t('contacts.cleanup.progress', { done: done, total: total }) : t('contacts.cleanup.progress_backup');
        $('cleanupProgressBar').style.width = `${total ? Math.round(100 * done / total) : 0}%`;
    }

    async function startDelete() {
        const keys = preview.contacts.map((c) => c.public_key).filter((k) => ticked.has(k));
        if (!keys.length || running) return;
        $('confirmCleanupBtn').disabled = true;
        try {
            const data = await send('POST', '/api/v1/contacts/cleanup', { scope: preview.scope, public_keys: keys });
            running = data.operation.id;
        } catch (err) {
            console.error('Cleanup not started:', err);
            showToast(t('contacts.toast.cleanup_failed', { error: explain(err) }), 'danger');
            $('confirmCleanupBtn').disabled = false;
            return;
        }
        $('cleanupPreviewBtn').disabled = true;
        pane('running');
        drawProgress(null);
        await follow();
        running = null;
        $('cleanupPreviewBtn').disabled = false;
        onDone();
    }

    async function follow() {
        let misses = 0;
        for (;;) {
            await new Promise((resolve) => setTimeout(resolve, POLL_MS));
            let op;
            try {
                op = (await send('GET', `/api/v1/operations/${running}`)).operation;
                misses = 0;
            } catch (err) {
                // 404: the server restarted. A few lost requests: a bad network
                if (err.status !== 404 && ++misses < 10) continue;
                return finish(t('contacts.cleanup.lost'), 'warning');
            }
            drawProgress(op.progress);
            if (op.state === 'running') continue;
            const p = op.progress || {};
            if (op.state === 'succeeded') return report(op.result);
            if (op.state === 'cancelled') return finish(t('contacts.cleanup.stopped', { count: p.deleted || 0 }), 'info');
            return finish(t('contacts.toast.cleanup_failed', { error: op.error }), 'danger');
        }
    }

    function report(result) {
        let text = t('contacts.cleanup.completed', { count: result.deleted });
        if (result.failed) text += t('contacts.cleanup.completed_failed', { count: result.failed });
        finish(text, result.failed ? 'warning' : 'success');
        const box = $('cleanupFailures');
        result.failures.forEach((f) => {
            const row = document.createElement('div');
            row.className = 'small text-break';
            row.textContent = `${f.name || f.public_key.slice(0, 12)}: ${t(KEPT[f.outcome] || OUTCOMES[f.outcome] || f.outcome)}`;
            box.appendChild(row);
        });
        if (result.backup) {
            const row = document.createElement('div');
            row.className = 'small text-muted text-break mt-2';
            row.textContent = t('contacts.cleanup.backup', { name: result.backup });
            box.appendChild(row);
        }
    }

    function finish(text, kind) {
        pane('done');
        $('cleanupProgressText').textContent = text;
        if (!$('cleanupModal').classList.contains('show')) showToast(text, kind);
    }

    async function cancelDelete() {
        $('cleanupCancelBtn').disabled = true;
        try {
            await send('POST', `/api/v1/operations/${running}/cancel`);
        } catch (err) {
            console.error('Cleanup not cancelled:', err);
            $('cleanupCancelBtn').disabled = false;
        }
    }

    // -- start -------------------------------------------------------------------

    function init(done) {
        if (!$('cleanupPreviewBtn')) return;
        onDone = done;
        $('autoCleanupSwitch').disabled = true;
        $('cleanupPreviewBtn').addEventListener('click', openPreview);
        $('autoCleanupSwitch').addEventListener('change', toggleNightly);
        $('cleanupSaveNightly').addEventListener('click', saveNightlyFilters);
        $('cleanupHour').addEventListener('change', (e) => saveSettings({ hour: parseInt(e.target.value, 10) }));
        document.querySelectorAll('.cleanup-section input, #cleanupScope').forEach((el) => {
            el.addEventListener(el.type === 'text' || el.type === 'number' ? 'input' : 'change', formChanged);
        });
        $('cleanupTickAll').addEventListener('click', () => tickAll(true));
        $('cleanupTickNone').addEventListener('click', () => tickAll(false));
        $('cleanupMore').addEventListener('click', drawMore);
        $('cleanupContactList').addEventListener('change', (e) => {
            if (e.target.checked) ticked.add(e.target.dataset.key); else ticked.delete(e.target.dataset.key);
            tickedChanged();
        });
        $('confirmCleanupBtn').addEventListener('click', startDelete);
        $('cleanupCancelBtn').addEventListener('click', cancelDelete);
        formChanged();
        loadSettings();
    }

    return { init: init };
})();
