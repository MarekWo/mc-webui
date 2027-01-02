"""Node names from the mesh never reach a map popup, a tooltip or an attribute
as markup (app/static/js/geo-utils.js mapLabel)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which('node')
JS = Path(__file__).resolve().parent.parent / 'app' / 'static' / 'js'
TEMPLATES = JS.parent.parent / 'templates'

ESCAPERS = r'(?:mapLabel|escapeHtml|escapeHtmlAttribute|esc|tHtml|jsArg)\('


@pytest.mark.skipif(NODE is None, reason='needs node')
def test_map_label_escapes_markup_and_quotes():
    script = 'const window = {};' + (JS / 'geo-utils.js').read_text(encoding='utf-8') + """
console.log(JSON.stringify(['<img src onerror=alert(1)>', '"onclick=x//', "'a&b'", 'Zażółć 👍', 7, null,
                            undefined].map(mapLabel)));"""
    out = subprocess.run([NODE, '-e', script], capture_output=True, text=True,
                         encoding='utf-8', timeout=30, check=True).stdout
    assert json.loads(out) == ['&#60;img src onerror=alert(1)&#62;', '&#34;onclick=x//',
                               '&#39;a&#38;b&#39;', 'Zażółć 👍', '7', '', '']


def raw_names(text: str) -> list:
    """Names put into a popup, a tooltip, an innerHTML or an attribute unescaped."""
    found = []
    for line in text.splitlines():
        if re.search(r'bindTooltip\(\s*[\w.]*\bname\b', line):
            found.append(line.strip())
        elif re.search(r'bindPopup\(|bindTooltip\(|innerHTML|title="|data-contact="', line):
            for expr in re.findall(r'\$\{((?:[^{}]|\{[^{}]*\})*)\}', line):
                if re.search(r'\bname\b|\bescapedName\b', expr) and not re.search(ESCAPERS, expr):
                    found.append(line.strip())
                    break
    return found


def test_the_scan_sees_a_raw_name():
    assert raw_names('m.bindPopup(`<b>${c.name}</b>`)')
    assert raw_names('m.bindTooltip(origin.name, {})')
    assert raw_names('td.innerHTML = `<i title="${list.map(c => c.name).join()}">`')
    assert raw_names('`<div data-contact="${escapedName}">`')
    assert not raw_names('m.bindPopup(`<b>${mapLabel(c.name)}</b>`)')


@pytest.mark.parametrize('path', sorted(JS.glob('*.js')), ids=lambda p: p.name)
def test_no_raw_name_in_html(path):
    assert raw_names(path.read_text(encoding='utf-8')) == []


def test_pages_that_use_map_label_load_it_first():
    for page, script in (('base.html', 'js/app.js'), ('contacts_base.html', 'js/contacts.js'),
                         ('path-analyzer.html', 'js/path-analyzer.js')):
        html = (TEMPLATES / page).read_text(encoding='utf-8')
        assert -1 < html.find('js/geo-utils.js') < html.find(script), page
