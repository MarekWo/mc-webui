"""checkEmojiOnlyContent (app/static/js/message-utils.js) under node: digits
alone ("73") are not emoji, keycaps and flags are (revision 7 server notes)."""

import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

NODE = shutil.which('node')
SOURCE = Path(__file__).resolve().parent.parent / 'app' / 'static' / 'js' / 'message-utils.js'

CASES = {
    '73': False, '123 456': False, '#': False, '*': False, '73 👍': False, 'hi': False,
    '@[Kosu] 73': False, '': False,
    '👍': True, '🇵🇱': True, '1️⃣': True, '#️⃣': True, '1️⃣2️⃣3️⃣': True, '👍🏽': True,
    '👨‍👩‍👧': True, '❤️': True, '😀 😀': True, '🏳️‍🌈': True, '⭐': True, '@[Kosu] 👍': True,
}


def function_source() -> str:
    text = SOURCE.read_text(encoding='utf-8')
    start = text.index('function checkEmojiOnlyContent(')
    end = re.compile(r'^}\s*$', re.M).search(text, start).end()
    return text[start:end]


@pytest.mark.skipif(NODE is None, reason='needs node')
def test_check_emoji_only_content():
    script = function_source() + f'''
const cases = {json.dumps(list(CASES))};
console.log(JSON.stringify(cases.map(t => checkEmojiOnlyContent(t).isEmojiOnly)));
'''
    out = subprocess.run([NODE, '-e', script], capture_output=True, text=True,
                         encoding='utf-8', timeout=30, check=True).stdout
    assert dict(zip(CASES, json.loads(out))) == CASES
