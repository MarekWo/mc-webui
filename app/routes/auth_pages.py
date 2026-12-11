"""Login, first-password setup and logout pages (R13).

Plain HTML forms, so they work without JavaScript in the Android WebView.
Their CSRF protection is a double-submit cookie: the form carries a random
value that must equal the ``mc_form_csrf`` cookie (a cross-site page can
neither read the cookie nor set it for our host).
"""

import logging
import secrets

from flask import Blueprint, current_app, g, redirect, render_template, request

from app.auth.guard import client_ip, cross_site_request, request_is_https, safe_next
from app.auth.service import AuthError
from app.auth.tokens import same
from app.i18n import make_helpers, resolve_lang

logger = logging.getLogger(__name__)

auth_pages_bp = Blueprint('auth_pages', __name__)

FORM_COOKIE = 'mc_form_csrf'

_ERRORS = {
    'invalid_password': 'auth.error.invalid_password',
    'invalid_setup_code': 'auth.error.invalid_setup_code',
    'too_many_attempts': 'auth.error.too_many_attempts',
    'password_too_short': 'auth.error.password_too_short',
    'password_too_long': 'auth.error.password_too_long',
    'password_required': 'auth.error.password_required',
    'passwords_differ': 'auth.error.passwords_differ',
    'form_expired': 'auth.error.form_expired',
    'already_set': 'auth.error.already_set',
    'setup_required': 'auth.error.setup_required',
}


def _guard():
    return current_app.extensions['mc_auth']


def _t(key, **kw):
    return make_helpers(resolve_lang())['t'](key, **kw)


def _form(template, status=200, error_code=None, **ctx):
    token = request.cookies.get(FORM_COOKIE) or secrets.token_urlsafe(24)
    error = _t(_ERRORS.get(error_code, 'auth.error.generic')) if error_code else None
    resp = current_app.make_response(
        (render_template(template, form_csrf=token, error=error, **ctx), status))
    resp.set_cookie(FORM_COOKIE, token, max_age=3600, path='/', httponly=True,
                    samesite='Strict', secure=request_is_https())
    resp.headers['Cache-Control'] = 'no-store'
    return resp


def _form_ok() -> bool:
    return same(request.form.get('csrf'), request.cookies.get(FORM_COOKIE))


def _logged_in_as_owner() -> bool:
    p = getattr(g, 'mc_principal', None)
    # A session opened from a viewer app is a session too, but not the owner:
    # it may still log in with the password.
    return p is not None and p.kind in ('session', 'auth_off') and p.is_owner


@auth_pages_bp.route('/login', methods=['GET', 'POST'])
def login():
    guard = _guard()
    nxt = safe_next(request.values.get('next', '/'))
    if not guard.enabled:
        return redirect(nxt)
    if not guard.service.has_password():
        return redirect('/setup')
    if request.method != 'POST':
        if _logged_in_as_owner():
            return redirect(nxt)
        return _form('login.html', next=nxt)
    if not _form_ok():
        return _form('login.html', 400, 'form_expired', next=nxt)
    browser_id = guard.service.known_browser_id(request.cookies.get(guard.known_cookie_name))
    try:
        session_id = guard.service.login(request.form.get('password', ''), client_ip(),
                                         request.headers.get('User-Agent'), browser_id)
    except AuthError as e:
        status = 429 if e.code == 'too_many_attempts' else 401
        logger.info("Login refused (%s) from %s", e.code, client_ip())
        return _form('login.html', status, e.code, next=nxt)
    logger.info("Owner logged in from %s", client_ip())
    g.mc_set_cookie = session_id
    g.mc_known_browser = guard.service.issue_known_browser(browser_id)
    return redirect(nxt)


@auth_pages_bp.route('/setup', methods=['GET', 'POST'])
def setup():
    guard = _guard()
    if not guard.enabled or guard.service.has_password():
        return redirect('/')
    if request.method != 'POST':
        return _form('setup.html')
    if not _form_ok():
        return _form('setup.html', 400, 'form_expired')
    password = request.form.get('password', '')
    if password != request.form.get('password2', ''):
        return _form('setup.html', 400, 'passwords_differ')
    try:
        session_id = guard.service.complete_setup(request.form.get('code', ''), password,
                                                  client_ip(), request.headers.get('User-Agent'))
    except AuthError as e:
        status = 429 if e.code == 'too_many_attempts' else 400
        logger.info("Setup refused (%s) from %s", e.code, client_ip())
        return _form('setup.html', status, e.code)
    g.mc_set_cookie = session_id
    g.mc_known_browser = guard.service.issue_known_browser()
    return redirect('/')


@auth_pages_bp.route('/logout', methods=['POST'])
def logout():
    """Ends this browser's session. A POST so that a link or an image on
    another site cannot log the owner out; SameSite=Lax keeps the cookie off
    cross-site POSTs anyway, so no CSRF value is needed here."""
    guard = _guard()
    session_id = request.cookies.get(guard.cookie_name)
    if session_id:
        guard.service.logout(session_id)
    g.mc_session_id = None
    g.mc_set_cookie = ''
    if request.accept_mimetypes.best == 'application/json' or request.is_json:
        return {'success': True}
    return redirect('/login')


@auth_pages_bp.route('/auth/app-signin', methods=['GET', 'POST'])
def app_signin():
    """App sign-on (API revision 8, tightened in 9): redeem a code from
    ``POST /api/v1/auth/web-session-code`` for a browser session of the
    device's role, then go to ``next`` (a same-site path only).

    The code is read from a form POST body only (revision 9): a GET, or a code
    in the query string, never signs in, so codes stay out of proxy access logs
    and history. A request sent by another site (``Sec-Fetch-Site`` cross-site
    or same-site, or a foreign ``Origin``) is refused before the code is
    looked at: such a POST arrives without our Lax session cookie, so the
    browser's owner session could not be seen and would be replaced (login
    CSRF, security review F1/F2). The app's web view loads the page itself
    (``Sec-Fetch-Site: none``) and passes.

    Refused, bad, used or expired: the redirect goes ahead, nobody is signed
    in, and the guard decides there (login page, or the anonymous demo
    viewer). An owner already signed in in this browser is never replaced by
    a viewer session.
    """
    guard = _guard()
    nxt = safe_next(request.values.get('next', '/'))
    resp = redirect(nxt)
    resp.headers['Cache-Control'] = 'no-store'
    resp.headers['Referrer-Policy'] = 'no-referrer'
    if not guard.enabled:
        return resp
    if request.method != 'POST':
        _signin_refused('not a POST')
        return resp
    why = cross_site_request()
    if why:
        _signin_refused(why, origin=request.headers.get('Origin'))
        return resp
    code = request.form.get('code')
    current = getattr(g, 'mc_principal', None)
    keep_owner = (current is not None and current.kind == 'session' and current.is_owner)
    session_id = guard.service.redeem_web_session_code(code, client_ip(),
                                                       request.headers.get('User-Agent'))
    if session_id is None:
        _signin_refused('bad, used or expired code')
        return resp
    new = guard.service.resolve_session(session_id)
    if keep_owner and (new is None or not new.is_owner):
        guard.service.logout(session_id)            # the code is spent, the owner stays
        return resp
    old = getattr(g, 'mc_session_id', None)
    if old and current is not None and current.via_device is not None:
        guard.service.logout(old)                   # one app session per web view
    g.mc_set_cookie = session_id
    g.mc_set_cookie_app = True                      # its cookie lives as long as it does
    return resp


def _signin_refused(why: str, origin=None) -> None:
    """Quiet past SIGNIN_FAILURES_PER_ADDRESS (the page is public). Never the code."""
    if not _guard().service.signin_failure_should_log(client_ip()):
        return
    extra = f" (Origin {origin[:80]!r})" if origin else ''
    logger.info("App sign-on refused (%s)%s from %s", why, extra, client_ip())
