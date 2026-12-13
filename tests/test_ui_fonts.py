"""Her pages' fonts ship with them in ui/fonts/ (2026-12): no page or stylesheet asks another site for a font, every
@font-face points at a WOFF2 file next to it, each family keeps the faces the pages used from Google Fonts and its
license, and Noto Serif JP (kept only in part: Google splits it into 124 files, 7.5 MB) still holds every character
of the Japanese labels the pages set in it.

The gateway lets a browser keep each font file for a year without asking again (speech/api.py,
_revalidate_page_assets), so a font file whose bytes change must get a new file name, written into its family's
stylesheet (ui/fonts/<folder>/<folder>.css, which is asked for again on every page view): under its old name a
browser that has it would keep the old file for a year."""
import ast
import mimetypes
import re
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
UI, FONTS = ROOT / 'ui', ROOT / 'ui' / 'fonts'
FAMILIES = {   # folder: (family, the faces Google Fonts served for the old @import: (style, weight))
    'fraunces': ('Fraunces', {('normal', '500'), ('italic', '500')}),
    'noto-serif-jp': ('Noto Serif JP', {('normal', '400'), ('normal', '600')}),
    'rajdhani': ('Rajdhani', {('normal', w) for w in ('300', '400', '500', '600', '700')}),
    'plus-jakarta-sans': ('Plus Jakarta Sans', {('normal', w) for w in ('400', '500', '600', '700')}),
}
# Simplified Chinese characters of the persona builder that Noto Serif JP does not have at all (in none of Google's
# 124 files): the browser draws them in another font, as it always did.
NOT_IN_THE_FONT = set('历现经记话说')
# Where the pages set text in var(--font-jp), and so where its labels come from (japanese_labels below).
JP_SELECTORS = {'.oa-wordmark .mark-jp', '.oa-wizard .head-text .who', '.oa-wizard .say .who',
                '.pb-slot .pb-slot-head label i', '.pb-field label i', '.oa-eyebrow i'}


def text(path):
    return path.read_text('utf-8')


def faces(folder):
    """Every @font-face rule of ui/fonts/<folder>/<folder>.css as a dict of its descriptors."""
    rules = re.findall(r'@font-face\s*\{([^}]*)\}', text(FONTS / folder / f'{folder}.css'))
    assert rules, folder
    return [dict((k.strip(), v.strip()) for k, v in (d.split(':', 1) for d in rule.split(';') if d.strip()))
            for rule in rules]


def page_sources():
    return sorted(UI.glob('*.html')) + sorted(UI.glob('*.css')) + sorted(UI.glob('*.js')) \
        + sorted(FONTS.glob('*/*.css')) + sorted((ROOT / 'speech' / 'static').glob('*.html'))


def test_no_page_asks_another_site_for_a_font():
    for path in page_sources():
        body = text(path)
        if path.suffix == '.css':          # a comment may say where a font came from
            body = re.sub(r'/\*.*?\*/', '', body, flags=re.S)
            assert not re.search(r'url\(\s*["\']?(?:https?:)?//', body), path
        assert 'fonts.googleapis.com' not in body and 'fonts.gstatic.com' not in body, path


def test_the_stylesheets_import_the_fonts_next_to_them():
    imports = {name: re.findall(r'@import url\("([^"]+)"\);', text(UI / name)) for name in ('openamika.css', 'use.css')}
    assert imports == {'openamika.css': ['fonts/fraunces/fraunces.css', 'fonts/noto-serif-jp/noto-serif-jp.css',
                                         'fonts/rajdhani/rajdhani.css'],
                       'use.css': ['fonts/plus-jakarta-sans/plus-jakarta-sans.css']}
    for found in imports.values():
        for relative in found:
            assert (UI / relative).is_file(), relative
    named = set(re.findall(r'--(?:font-[a-z]+|u-font):\s*"([^"]+)"', text(UI / 'openamika.css') + text(UI / 'use.css')))
    assert named == {family for family, _ in FAMILIES.values()}


@pytest.mark.parametrize('folder', sorted(FAMILIES))
def test_each_face_points_at_a_woff2_file_in_its_folder(folder):
    family, wanted = FAMILIES[folder]
    rules = faces(folder)
    used = set()
    for rule in rules:
        assert rule['font-family'] == f"'{family}'" and rule['font-display'] == 'swap' and rule['unicode-range'], rule
        source = re.fullmatch(r'url\("([a-z0-9-]+\.woff2)"\) format\(\'woff2\'\)', rule['src'])
        assert source, rule['src']
        data = (FONTS / folder / source.group(1)).read_bytes()
        assert data[:4] == b'wOF2', source.group(1)
        used.add(source.group(1))
    assert {(r['font-style'], r['font-weight']) for r in rules} == wanted
    assert used == {p.name for p in (FONTS / folder).glob('*.woff2')}, 'every file is used, and only these'
    assert set(p.suffix for p in (FONTS / folder).iterdir()) == {'.css', '.txt', '.woff2'}


@pytest.mark.parametrize('folder', sorted(FAMILIES))
def test_each_family_carries_its_license(folder):
    license_text = text(FONTS / folder / 'OFL.txt')
    assert license_text.splitlines()[0].strip()                     # the font's own copyright notice comes first
    assert 'SIL OPEN FONT LICENSE Version 1.1 - 26 February 2007' in license_text
    assert 'OTHER DEALINGS IN THE FONT SOFTWARE.' in license_text
    assert f'ui/fonts/{folder}/' in text(ROOT / 'THIRD_PARTY_NOTICES.md')


def codepoints(unicode_range):
    out = set()
    for part in unicode_range.split(','):
        first, _, last = part.strip()[2:].partition('-')
        out.update(range(int(first, 16), int(last or first, 16) + 1))
    return out


def japanese_labels():
    """Each piece of text the pages set in var(--font-jp), from the page sources, with where it comes from."""
    def found(where, pattern, body, flags=0):
        items = re.findall(pattern, body, flags)
        assert items, f'{where}: the pattern no longer finds its labels; update tests/test_ui_fonts.py'
        return [(where, item) for item in items]
    setup_js, labels = text(UI / 'setup.js'), []
    for page in sorted(UI.glob('*.html')):
        labels += [(page.name, item) for item in re.findall(r'class="oa-eyebrow[^"]*"[^>]*>.*?<i>([^<]*)</i>', text(page))]
    labels += found('common.js .mark-jp', r'class="mark-jp">([^<]*)<', text(UI / 'common.js'))
    labels += found('use.js first-run .who', r'class: "who", text: \w+ \+ "([^"]*)"', text(UI / 'use.js'))
    story = re.search(r'const STORY_LABELS = \{(.*?)\};', setup_js, re.S).group(1)
    labels += found('setup.js STORY_LABELS', r':\s*\["[^"]*",\s*"([^"]*)"\]', story)
    labels += found('setup.js DAY_ORDER', r'"([^"]+)"', re.search(r'const DAY_ORDER = \[([^\]]*)\]', setup_js).group(1))
    about = re.search(r'const ABOUT_FIELDS = \[(.*?)\];', setup_js, re.S).group(1)
    labels += found('setup.js ABOUT_FIELDS', r'\["[^"]*",\s*"[^"]*",\s*"([^"]*)"\]', about)
    assert sum(where.endswith('.html') for where, _ in labels) >= 10, 'the section names of setup.html and tools.html'
    return labels


def test_the_pages_set_text_in_the_japanese_serif_only_where_the_labels_come_from():
    css = text(UI / 'openamika.css') + text(UI / 'use.css') + ''.join(text(p) for p in (ROOT / 'speech' / 'static').glob('*.html'))
    selectors = set()
    for match in re.finditer(r'font-family:\s*var\(--font-jp\)', css):
        rule_start = css.rfind('}', 0, match.start()) + 1
        selectors.add(' '.join(css[rule_start:css.index('{', rule_start)].split()))
    assert selectors == JP_SELECTORS


def test_noto_serif_jp_holds_every_character_of_the_japanese_labels():
    kept = set()
    for rule in faces('noto-serif-jp'):
        kept |= codepoints(rule['unicode-range'])
    missing = {}
    for where, label in japanese_labels():
        for char in label:
            if not char.isspace() and ord(char) not in kept and char not in NOT_IN_THE_FONT:
                missing.setdefault(char, where)
    assert not missing, ('characters with no Noto Serif JP file in ui/fonts/noto-serif-jp (add the slice that holds '
                         f'each, see the head of noto-serif-jp.css): {missing}')
    for char in 'Amika· ':                # a name in Latin letters before the Japanese one (the first-run window)
        assert char.isspace() or ord(char) in kept


# ── how the gateway serves them: a page view asks again for the stylesheets, never for a font file it has ──

KEPT_A_YEAR = 'public, max-age=31536000, immutable'


@pytest.fixture
def served_ui():
    """ui/ as speech/api.py serves it: its own _revalidate_page_assets (lifted from api.py by AST: the gateway itself
    needs the speech stack) around Starlette's StaticFiles, with the type api.py gives .woff2."""
    pytest.importorskip('httpx')
    from starlette.applications import Starlette
    from starlette.middleware import Middleware
    from starlette.middleware.base import BaseHTTPMiddleware
    from starlette.routing import Mount
    from starlette.staticfiles import StaticFiles
    from starlette.testclient import TestClient
    source = (ROOT / 'speech' / 'api.py').read_text('utf-8')
    assert 'mimetypes.add_type("font/woff2", ".woff2")' in source
    node = next(n for n in ast.parse(source).body
                if isinstance(n, ast.AsyncFunctionDef) and n.name == '_revalidate_page_assets')
    node.decorator_list = []
    namespace = {'Request': object, 'DROPPED_FILE_HEADERS': {}}
    exec(compile(ast.Module([node], type_ignores=[]), '<speech/api.py>', 'exec'), namespace)
    mimetypes.add_type('font/woff2', '.woff2')
    app = Starlette(routes=[Mount('/ui', StaticFiles(directory=str(UI)))],
                    middleware=[Middleware(BaseHTTPMiddleware, dispatch=namespace['_revalidate_page_assets'])])
    with TestClient(app) as client:
        yield client


def test_a_font_file_is_kept_a_year_and_its_stylesheet_is_asked_for_again(served_ui):
    for path in sorted(FONTS.glob('*/*.woff2')):
        url = '/ui/' + path.relative_to(UI).as_posix()
        first = served_ui.get(url)
        assert first.status_code == 200 and first.headers['content-type'] == 'font/woff2', url
        assert first.headers['cache-control'] == KEPT_A_YEAR, url
        again = served_ui.get(url, headers={'If-None-Match': first.headers['etag']})
        assert again.status_code == 304 and again.headers['cache-control'] == KEPT_A_YEAR, url
    for url in ['/ui/' + p.relative_to(UI).as_posix() for p in sorted(FONTS.glob('*/*.css'))] + [
            '/ui/openamika.css', '/ui/use.css', '/ui/use.js', '/ui/fonts/rajdhani/OFL.txt']:
        assert served_ui.get(url).headers['cache-control'] == 'no-cache', url
    missing = served_ui.get('/ui/fonts/rajdhani/rajdhani-900-latin.woff2')       # no such face: nothing is kept
    assert missing.status_code == 404 and missing.headers['cache-control'] == 'no-cache'
