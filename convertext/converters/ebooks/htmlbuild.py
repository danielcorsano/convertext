"""Kindle-safe HTML fragment rendering for Document content blocks.

One renderer shared by the MOBI v6, KF8/AZW3 and EPUB writers so every block
type is emitted the same way. Callers pass their own escape function (MOBI/KF8
use html.escape, EPUB uses converters.utils.escape_html) and interleave their
own structure (page breaks, chapters, TOC offsets). Images render only when the
caller supplies an ``img_ref`` resolver, since the recindex depends on the
writer's record layout.

``legacy`` selects the MOBI v6 vocabulary, the HTML 3.2-era markup a Kindle's
MOBI renderer understands (``align=``, ``<tt>``, ``<strike>``); without it the
output is valid XHTML 5 for EPUB and KF8 (``style=``, ``<code>``, ``<s>``).
"""

import html as _html


def _default_escape(s: str) -> str:
    return _html.escape(s, quote=True)


def _text_html(text: str, escape, pre: bool = False) -> str:
    """Escape text, turning line breaks into <br/>; preformatted spaces become no-break."""
    if pre:
        text = text.replace(' ', '\u00a0')
    return '<br/>'.join(escape(line) for line in text.split('\n'))


_WRAPPERS = {
    False: (('mono', 'code'), ('sup', 'sup'), ('sub', 'sub'), ('strike', 's'), ('underline', 'u'),
            ('italic', 'i'), ('bold', 'b')),
    True: (('mono', 'tt'), ('sup', 'sup'), ('sub', 'sub'), ('strike', 'strike'), ('underline', 'u'),
           ('italic', 'i'), ('bold', 'b')),
}


def _run_html(run: dict, escape, pre: bool = False, legacy: bool = False) -> str:
    s = _text_html(run.get('text', ''), escape, pre)
    for flag, tag in _WRAPPERS[legacy]:
        if run.get(flag) and not (pre and flag == 'mono'):  # preformatted text is monospace already
            s = f'<{tag}>{s}</{tag}>'
    return s


def _align(block: dict, legacy: bool) -> str:
    align = block.get('align')
    if align not in ('center', 'right'):
        return ''
    return f' align="{align}"' if legacy else f' style="text-align: {align}"'


def _cell(value, escape) -> str:
    return '' if value is None else _text_html(str(value), escape)


def _runs_html(runs: list, escape, link_ref, pre: bool = False, legacy: bool = False) -> str:
    """Render runs, wrapping consecutive runs that share an href in one anchor."""
    out = []
    i = 0
    while i < len(runs):
        href = runs[i].get('href')
        j = i
        while j < len(runs) and runs[j].get('href') == href:
            j += 1
        inner = ''.join(_run_html(r, escape, pre, legacy) for r in runs[i:j])
        attr = link_ref(href) if href and link_ref else None
        out.append(f'<a {attr}>{inner}</a>' if attr else inner)
        i = j
    return ''.join(out)


def block_to_html(block: dict, escape=None, img_ref=None, link_ref=None, legacy: bool = False) -> str:
    """Render one content block to a Kindle-safe HTML fragment ('' if empty).

    ``img_ref`` maps an image block's name to a complete ``<img>`` tag (each
    format spells the reference differently — MOBI uses ``recindex``, EPUB a
    ``src`` path) and ``link_ref`` maps a run's href to anchor attributes.
    Without them images and links render as before: dropped, and as plain text.
    """
    if escape is None:
        escape = _default_escape
    t = block.get('type')

    if t == 'image':
        return (img_ref(block.get('name')) or '') if img_ref else ''

    if t == 'heading':
        level = min(max(int(block.get('level') or 1), 1), 6)
        runs = block.get('runs')
        inner = (_runs_html(runs, escape, link_ref, legacy=legacy) if runs
                 else _text_html(block.get('data', ''), escape))
        return f'<h{level}{_align(block, legacy)}>{inner}</h{level}>' if inner else ''

    if t in ('paragraph', 'text'):
        runs = block.get('runs')
        pre = bool(block.get('pre'))
        if runs:
            inner = _runs_html(runs, escape, link_ref, pre, legacy)
        else:
            inner = _text_html(block.get('data', ''), escape, pre)
        if not inner:
            return ''
        if pre:
            html = f'<p width="0pt"><tt>{inner}</tt></p>' if legacy else f'<pre>{inner}</pre>'
        else:
            html = f'<p{_align(block, legacy)}>{inner}</p>'
        return f'<blockquote>{html}</blockquote>' if block.get('quote') else html

    if t == 'run':
        inner = _run_html(block, escape, legacy=legacy)
        return f'<p>{inner}</p>' if inner else ''

    if t == 'table':
        parts = ['<table>']
        headers = block.get('headers')
        if headers:
            parts.append('<tr>' + ''.join(f'<th>{_cell(h, escape)}</th>' for h in headers) + '</tr>')
        for row in block.get('rows', []):
            parts.append('<tr>' + ''.join(f'<td>{_cell(c, escape)}</td>' for c in row) + '</tr>')
        parts.append('</table>')
        return ''.join(parts)

    if t == 'list':
        tag = 'ol' if block.get('ordered') else 'ul'
        item_runs = block.get('item_runs')
        if item_runs:
            items = ''.join(f'<li>{_runs_html(r, escape, link_ref, legacy=legacy)}</li>' for r in item_runs)
        else:
            items = ''.join(f'<li>{_cell(it, escape)}</li>' for it in block.get('items', []))
        return f'<{tag}>{items}</{tag}>' if items else ''

    if t == 'rule':
        return '<hr/>'

    if t == 'link':
        return f'<p>{escape(block.get("text", ""))} ({escape(block.get("url", ""))})</p>'

    return ''  # unknown block type: no inline HTML
