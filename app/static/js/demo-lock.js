/**
 * Viewer role (demo mode) — the visible half of the guard.
 *
 * Since 3.0 (R13) a demo visitor is a viewer and the server refuses these
 * actions (app/auth/roles.py); this file exists
 * so a visitor sees *why* a control does nothing instead of clicking it and
 * getting an error. Greying out rather than hiding is deliberate: the instance
 * is shared to show mc-webui off, and a feature nobody can see is a feature
 * nobody is impressed by.
 *
 * Loaded from _head_i18n.html, so it runs on all eight entry points including
 * the six fullscreen iframes — the console among them, which is the one page
 * where hiding the controls would matter most.
 *
 * Marking things up:
 *   data-demo-lock            disable every control inside (or the element
 *                             itself, when it is a control)
 *   data-demo-lock="hide"     remove it from the page instead
 *   data-demo-lock-exempt     leave this subtree alone
 *
 * Anything rendered later by JS is caught by a MutationObserver, because most of
 * the dangerous buttons in this app (channel delete, region delete, repeater
 * actions) are written into a list long after DOMContentLoaded.
 */

(function () {
    'use strict';

    const LOCK_CLASS = 'demo-locked';
    const CONTROLS = 'input, select, textarea, button, a.btn, [contenteditable="true"]';

    /** Locked = this visitor is a viewer, not the signed-in owner. */
    function isLocked() {
        const auth = window.MC_AUTH || {};
        return auth.mode === 'on' && auth.role === 'viewer';
    }

    function isDemo() {
        return !!(window.MC_DEMO && window.MC_DEMO.enabled);
    }

    // Background writes the page makes by itself (read markers): refused for a
    // viewer when viewers may not send, and not something the user clicked.
    const SILENT_WRITES = /\/api\/read_status\//;

    function tr(key, fallback) {
        const value = typeof window.t === 'function' ? window.t(key) : key;
        // A missing key resolves to the key itself; prefer readable English to that.
        return value === key ? fallback : value;
    }

    // ============================================================
    // Applying the lock
    // ============================================================

    function lockControl(el) {
        if (el.dataset.demoLocked === '1') return;
        el.dataset.demoLocked = '1';

        if ('disabled' in el) {
            el.disabled = true;
        }
        el.classList.add(LOCK_CLASS);
        el.setAttribute('aria-disabled', 'true');
        // Keep the original tooltip recoverable, in case the page is unlocked
        // later without a reload.
        if (el.title) el.dataset.demoTitle = el.title;
        el.title = isDemo() ? tr('demo.locked_title', 'Disabled in demo mode')
                            : tr('auth.viewer_locked_title', 'Only the owner can do this');

        // A disabled <a> still navigates, and a disabled element still fires
        // click handlers bound to an ancestor — so refuse the event outright.
        if (!el.dataset.demoBound) {
            el.dataset.demoBound = '1';
            el.addEventListener('click', swallow, true);
        }
    }

    function swallow(event) {
        event.preventDefault();
        event.stopImmediatePropagation();
        notifyBlocked();
    }

    function applyTo(container) {
        if (container.dataset.demoLock === 'hide') {
            container.remove();
            return;
        }

        if (container.matches(CONTROLS)) {
            lockControl(container);
        }
        container.querySelectorAll(CONTROLS).forEach(function (el) {
            if (el.closest('[data-demo-lock-exempt]')) return;
            lockControl(el);
        });

        container.classList.add('demo-locked-region');
    }

    function apply(root) {
        (root || document).querySelectorAll('[data-demo-lock]').forEach(applyTo);
    }

    // ============================================================
    // Telling the visitor why
    // ============================================================

    let lastNotice = 0;

    function notifyBlocked() {
        // Several handlers can fire for one click; one message per second is plenty.
        const now = Date.now();
        if (now - lastNotice < 1000) return;
        lastNotice = now;

        // A viewer outside the demo (a device paired as viewer, signed in from
        // mc-app since API revision 8) is not "in demo mode"
        const message = isDemo()
            ? tr('demo.blocked_toast', 'This instance runs in demo mode — the action is disabled.')
            : tr('auth.viewer_blocked_toast', 'You are signed in as a viewer: only the owner can do this.');

        if (typeof window.showNotification === 'function') {
            window.showNotification(message, 'warning');
        } else if (typeof window.showToast === 'function') {
            window.showToast(message, 'warning');
        } else {
            console.info('[demo] ' + message);
        }
    }

    // ============================================================
    // The server is the real guard — report what it refuses
    // ============================================================

    /**
     * A stale page, an un-marked control or a direct call can still reach a
     * locked endpoint. The server answers 403 forbidden; turn that into the
     * same message rather than whatever "failed" text the caller would show.
     * Only for writes: a refused background read stays silent.
     */
    function interceptFetch() {
        const original = window.fetch;
        if (!original || original.__demoWrapped) return;

        const wrapped = function (input, init) {
            const method = String((init && init.method) || (input && input.method) || 'GET').toUpperCase();
            return original.call(this, input, init).then(function (response) {
                const url = String((input && input.url) || input || '');
                if (response.status === 403 && method !== 'GET' && method !== 'HEAD'
                        && !SILENT_WRITES.test(url)) {
                    // Peek without consuming: the caller still needs the body.
                    response.clone().json().then(function (body) {
                        if (body && body.error === 'forbidden') notifyBlocked();
                    }).catch(function () { /* not JSON — not ours */ });
                }
                return response;
            });
        };
        wrapped.__demoWrapped = true;
        window.fetch = wrapped;
    }

    window.demoIsLocked = isLocked;

    // ============================================================
    // Start
    // ============================================================

    function start() {
        if (!isLocked()) return;

        document.documentElement.classList.add('demo-mode-locked');
        apply(document);

        // Dangerous controls are routinely rendered into a list after load.
        const observer = new MutationObserver(function (mutations) {
            for (const mutation of mutations) {
                for (const node of mutation.addedNodes) {
                    if (node.nodeType !== 1) continue;
                    if (node.matches && node.matches('[data-demo-lock]')) applyTo(node);
                    if (node.querySelectorAll) apply(node);
                }
            }
        });
        observer.observe(document.documentElement, { childList: true, subtree: true });

        interceptFetch();
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', start);
    } else {
        start();
    }
})();
