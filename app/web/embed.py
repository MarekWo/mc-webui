"""The web UI inside mc-app's web view ("embed=app", API revision 8).

Three query parameters, accepted on any page and on /auth/app-signin:

- ``embed=app`` hides the web UI's own top navigation, menu and floating
  buttons where the app has its own (``embed=off`` ends it);
- ``theme=light|dark`` is the app's theme;
- ``lang=<code>`` is the app's language (the ordinary ``mc_lang`` cookie).

They are remembered in cookies, so links inside the web view keep the look
without carrying the parameters: browser-session cookies for embed and theme,
the ordinary one-year ``mc_lang`` for the language. The theme is applied by each template's
pre-apply script (it also writes the web UI's own localStorage key, so the
page's theme code agrees). None of this is a credential or a permission.
"""

from typing import Optional

from flask import g, request

EMBED_COOKIE = 'mc_embed'
THEME_COOKIE = 'mc_embed_theme'
THEMES = ('light', 'dark')
COOKIE_SECONDS = 365 * 86400


SIGNIN_PATH = '/auth/app-signin'


def _arg(name: str) -> Optional[str]:
    # The sign-in page also takes them from its form POST (the preferred way)
    source = request.values if request.path == SIGNIN_PATH else request.args
    v = source.get(name)
    return v.strip().lower() if isinstance(v, str) else None


def read() -> None:
    """before_request: the embed state of this request into ``g``."""
    from app.i18n import available_languages
    embed_arg, theme_arg, lang_arg = _arg('embed'), _arg('theme'), _arg('lang')
    embed = request.cookies.get(EMBED_COOKIE) == 'app'
    if embed_arg is not None:
        embed = embed_arg == 'app'
    theme = request.cookies.get(THEME_COOKIE)
    if theme_arg in THEMES:
        theme = theme_arg
    g.mc_embed = embed
    g.mc_embed_theme = theme if embed and theme in THEMES else None
    g.mc_embed_set = {}
    if embed_arg is not None:
        g.mc_embed_set[EMBED_COOKIE] = 'app' if embed else ''
    if theme_arg in THEMES:
        g.mc_embed_set[THEME_COOKIE] = theme_arg
    if lang_arg:
        try:
            langs = available_languages()
        except Exception:
            langs = []
        if lang_arg in langs:
            g.mc_lang_override = lang_arg
            from app.i18n import LANG_COOKIE
            g.mc_embed_set[LANG_COOKIE] = lang_arg


def write(response):
    """after_request: remember what the parameters asked for."""
    from app.auth.guard import request_is_https     # Secure behind a TLS proxy too
    for name, value in (getattr(g, 'mc_embed_set', None) or {}).items():
        if value == '':
            response.delete_cookie(name, path='/')
        else:
            # Readable by the page (the theme), not a secret; Lax like mc_lang.
            # The embed cookies last as long as the browser (the app sends them
            # again at every sign-in): a stray ?embed=app link must not leave
            # an ordinary browser without its menu for a year.
            response.set_cookie(name, value, path='/', samesite='Lax', secure=request_is_https(),
                                max_age=COOKIE_SECONDS if name not in (EMBED_COOKIE, THEME_COOKIE)
                                else None)
    return response


def template_vars() -> dict:
    return {'embed_app': bool(getattr(g, 'mc_embed', False)),
            'embed_theme': getattr(g, 'mc_embed_theme', None)}


def install(app) -> None:
    app.before_request(read)
    app.after_request(write)
