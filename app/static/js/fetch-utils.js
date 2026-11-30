/**
 * fetchJson() — fetch + JSON parse with one place to explain a non-JSON answer.
 *
 * Call sites used to do `const resp = await fetch(u); const data = await resp.json();`.
 * That parse throws `SyntaxError: Unexpected token '<', "<!DOCTYPE "...` whenever
 * something in front of the app answers instead of the app: a reverse proxy's
 * auth page, a Cloudflare Access login after the session expires, a gateway
 * error page. Some panes printed that exception at the user verbatim (seen
 * 2026-09-08 on an instance published through Cloudflare Zero Trust — the
 * server itself had answered a clean `{"success": false, ...}` 504, but the
 * expired Access session meant the browser never saw it).
 *
 * The return value is the parsed body, so the usual `data.success` / `data.error`
 * checks keep working unchanged. Anything that goes wrong before that is
 * reported in the same shape the API itself uses, so callers need no new branch:
 *
 *   { success: false, error: <translated sentence>, http_status, non_json|offline }
 *
 * An error the API itself sent as JSON is passed through untouched, keeping the
 * server's own message ("No reply from repeater within 10s" and friends).
 */
async function fetchJson(url, options) {
    let resp;
    try {
        resp = await fetch(url, options);
    } catch (e) {
        // Connection refused/dropped, DNS, TLS, or a service worker that
        // answered nothing. No status to report.
        return { success: false, offline: true, error: t('common.network_error') };
    }

    let text;
    try {
        text = await resp.text();
    } catch (e) {
        return { success: false, http_status: resp.status, error: t('common.network_error') };
    }

    if (text === '') {
        // 204, or an error with no body at all
        if (resp.ok) return { success: true, http_status: resp.status };
        return {
            success: false,
            non_json: true,
            http_status: resp.status,
            error: t('common.error.not_json', { status: resp.status }),
        };
    }

    try {
        return JSON.parse(text);
    } catch (e) {
        // 401/403 is the signature of a login gate in front of the app; other
        // statuses read as a gateway or a wrong URL. Either way the body is a
        // web page, and showing its parse error helps nobody.
        const authGate = resp.status === 401 || resp.status === 403;
        console.error(`fetchJson(${url}): HTTP ${resp.status}, body is not JSON:`,
                      text.slice(0, 120));
        return {
            success: false,
            non_json: true,
            http_status: resp.status,
            error: t(authGate ? 'common.error.not_json_auth' : 'common.error.not_json',
                     { status: resp.status }),
        };
    }
}

window.fetchJson = fetchJson;

/*
 * Auth plumbing (R13). One wrapper around window.fetch, so the ~200 call sites
 * stay as they are:
 *
 * - same-origin writes carry X-CSRF-Token (the browser session's CSRF value,
 *   rendered into the page by _head_i18n.html);
 * - a JSON 401 auth_required/setup_required sends the whole window (not just a
 *   fullscreen iframe) to the login page, and a 403 csrf_failed reloads once
 *   (the session was replaced in another tab).
 */
(function () {
    if (window.__mcFetchWrapped || typeof window.fetch !== 'function') return;
    window.__mcFetchWrapped = true;
    const origFetch = window.fetch.bind(window);

    function csrfValue() {
        return (window.MC_AUTH && window.MC_AUTH.csrf) || '';
    }

    function sameOrigin(input) {
        try {
            const url = new URL(typeof input === 'string' ? input : (input && input.url) || '',
                                window.location.href);
            return url.origin === window.location.origin;
        } catch (e) {
            return false;
        }
    }

    function goToLogin(setup) {
        const top = window.top || window;
        if (setup) { top.location.href = '/setup'; return; }
        const next = top.location.pathname + top.location.search;
        top.location.href = '/login' + (next && next !== '/' ? '?next=' + encodeURIComponent(next) : '');
    }

    window.fetch = async function (input, init) {
        init = init || {};
        // Every same-origin request carries it: writes need it, and so do the
        // few GETs that transmit on the radio (app/auth/roles.py TRANSMITTING_GETS).
        if (sameOrigin(input) && csrfValue()) {
            const headers = new Headers(init.headers || (input && input.headers) || undefined);
            if (!headers.has('X-CSRF-Token')) headers.set('X-CSRF-Token', csrfValue());
            init = Object.assign({}, init, { headers: headers });
        }
        const resp = await origFetch(input, init);
        if ((resp.status === 401 || resp.status === 403) && sameOrigin(input)
                && (resp.headers.get('Content-Type') || '').includes('application/json')) {
            resp.clone().json().then(body => {
                // 2.x /api answers {error: "code"}, /api/v1 {error: {code, message}}
                let err = body && body.error;
                if (err && typeof err === 'object') err = err.code;
                if (err === 'auth_required' || err === 'invalid_token') goToLogin(false);
                else if (err === 'setup_required') goToLogin(true);
                else if (err === 'csrf_failed') {
                    // At most one reload a minute, so a persistent failure cannot loop.
                    const last = Number(sessionStorage.getItem('mcCsrfReloadAt') || 0);
                    if (Date.now() - last > 60000) {
                        sessionStorage.setItem('mcCsrfReloadAt', String(Date.now()));
                        window.location.reload();
                    }
                }
            }).catch(() => {});
        }
        return resp;
    };

    // Socket.IO: `auth` as a function is evaluated on every (re)connect.
    window.mcSocketAuth = function (cb) {
        cb({ csrf: csrfValue() });
    };
    // Settings → "Sign out" (base.html).
    document.addEventListener('click', (event) => {
        const btn = event.target && event.target.closest && event.target.closest('#authLogoutBtn');
        if (!btn) return;
        btn.disabled = true;
        origFetch('/logout', { method: 'POST', headers: { 'Accept': 'application/json' } })
            .finally(() => { (window.top || window).location.href = '/login'; });
    });

    window.mcWatchSocketAuth = function (socket) {
        if (!socket || typeof socket.on !== 'function') return;
        let probedAt = 0;
        socket.on('connect_error', (err) => {
            const reason = err && err.message;
            // Without a valid session the server refuses the transport itself
            // (app/web/gate.py): no reason comes through. Ask over HTTP; a 401
            // there goes to the login page (fetch wrapper above).
            if (err && err.type === 'TransportError' && Date.now() - probedAt > 10000) {
                probedAt = Date.now();
                window.fetch('/api/v1/auth/me').catch(() => {});
            }
            if (reason === 'auth_required' || reason === 'csrf_failed') {
                socket.disconnect();
                goToLogin(false);
            } else if (reason === 'forbidden') {
                socket.disconnect();
            }
        });
    };
})();
