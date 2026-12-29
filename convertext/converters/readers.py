"""Shared source readers producing the intermediate Document.

One implementation each for plain text, HTML, Markdown and PDF, used by every
converter that ingests these formats, plus ``read_source`` to dispatch on the
extension. Plain-text parsing understands the ``Title`` / ``=====`` /
``By: Author`` header; HTML, Markdown, EPUB and Kindle text all go through
``collect_blocks``.
"""

import base64
import codecs
import hashlib
import posixpath
import re
import warnings
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import unquote

from convertext.converters.base import Document


def _encoding(config: Optional[Dict[str, Any]]) -> str:
    return (config or {}).get('documents', {}).get('encoding', 'utf-8')


_BOMS = ((codecs.BOM_UTF8, 'utf-8-sig'), (codecs.BOM_UTF32_LE, 'utf-32'),
         (codecs.BOM_UTF32_BE, 'utf-32'), (codecs.BOM_UTF16_LE, 'utf-16'),
         (codecs.BOM_UTF16_BE, 'utf-16'))


def decode_text(raw: bytes, encoding: str = 'utf-8', strict: bool = False) -> str:
    """Decode a text file: a byte-order mark wins, then the configured encoding.

    Undecodable input falls back to Windows-1252 with a warning, or raises
    UnicodeDecodeError when ``strict`` (so a parser can honour a declared charset).
    """
    for bom, codec in _BOMS:
        if raw.startswith(bom):
            return raw.decode(codec)
    try:
        return raw.decode(encoding)
    except UnicodeDecodeError:
        if strict:
            raise
        warnings.warn(f"Text is not valid {encoding}; read as Windows-1252", stacklevel=3)
        return raw.decode('cp1252', errors='replace')


def _read_lines(path: Path, config: Optional[Dict[str, Any]]) -> str:
    text = decode_text(path.read_bytes(), _encoding(config))
    return text.replace('\r\n', '\n').replace('\r', '\n')


def read_txt(path: Path, config: Optional[Dict[str, Any]] = None) -> Document:
    """Read plain text, honoring an optional Title / By: header.

    Paragraphs are separated by blank lines; the line breaks inside one are
    the file's wrapping, not the author's, so its lines join with spaces.
    """
    doc = Document()
    lines = _read_lines(path, config).split('\n')
    i = 0
    if len(lines) >= 2 and lines[1].strip() and all(c == '=' for c in lines[1].strip()):
        doc.metadata['title'] = lines[0].strip()
        i = 2
        while i < len(lines) and not lines[i].strip():
            i += 1
        if i < len(lines) and lines[i].startswith('By:'):
            doc.metadata['author'] = lines[i][3:].strip()
            i += 1
        while i < len(lines) and not lines[i].strip():
            i += 1

    for para in re.split(r'\n[ \t]*\n', '\n'.join(lines[i:])):
        text = ' '.join(line.strip() for line in para.split('\n') if line.strip())
        if text:
            doc.add_paragraph(text)
    return doc


def image_format(filename: str) -> str:
    """Normalise an image filename's extension to the format tag writers use."""
    fmt = Path(filename).suffix.lstrip('.').lower()
    return 'jpg' if fmt in ('', 'jpeg') else fmt


def data_uri_image(href: str):
    """Decode a base64 ``data:`` image URI to (name, data, format), or None."""
    header, _, payload = href.partition(',')
    if 'base64' not in header:
        return None
    try:
        data = base64.b64decode(payload)
    except ValueError:
        return None
    subtype = header.split('/')[-1].split(';')[0]
    # blake2b, not md5: fast, and md5 is unavailable on FIPS-locked hosts.
    name = f'data:{hashlib.blake2b(data, digest_size=8).hexdigest()}'
    return name, data, image_format(f'x.{subtype}')


def file_image_resolver(base_dir: Path):
    """Return a resolver mapping an <img> src to (name, data, format).

    Handles both files beside the document and inline ``data:`` URIs, the two
    ways a standalone HTML page carries images.
    """
    def resolve(href: str):
        if href.startswith('data:'):
            return data_uri_image(href)

        # Treat a rooted href as relative to the document, not to the filesystem.
        relative = unquote(href).lstrip('/\\')
        target = base_dir / relative
        try:
            data = target.read_bytes()
        except (OSError, ValueError):
            return None
        return str(target), data, image_format(target.name)

    return resolve


def read_html(path: Path, config: Optional[Dict[str, Any]] = None) -> Document:
    """Read HTML (or .htm), capturing title, paragraphs, headings and images."""
    from bs4 import BeautifulSoup
    doc = Document()
    raw = path.read_bytes()
    try:
        content: Any = decode_text(raw, _encoding(config), strict=True)
    except UnicodeDecodeError:
        content = raw  # the parser honours the page's declared charset
    soup = BeautifulSoup(content, 'html.parser')

    title_tag = soup.find('title')
    if title_tag and title_tag.get_text().strip():
        doc.metadata['title'] = title_tag.get_text().strip()
    else:
        h1 = soup.find('h1')
        if h1 and h1.get_text().strip():
            doc.metadata['title'] = h1.get_text().strip()

    def load_stylesheet(href: str):
        if '://' in href:
            return None
        try:
            return (path.parent / unquote(href.split('#')[0].split('?')[0]).lstrip('/\\')).read_text(
                encoding=_encoding(config), errors='replace')
        except (OSError, ValueError):
            return None

    collect_blocks(soup, doc, src=path.name,
                   resolve_image=file_image_resolver(path.parent),
                   load_stylesheet=load_stylesheet)
    return doc


def read_markdown(path: Path, config: Optional[Dict[str, Any]] = None) -> Document:
    """Read Markdown, capturing its blocks and images; the first h1 is the title."""
    import markdown
    from bs4 import BeautifulSoup
    doc = Document()
    html = markdown.markdown(_read_lines(path, config), extensions=['tables', 'fenced_code'])
    soup = BeautifulSoup(html, 'html.parser')
    h1 = soup.find('h1')
    if h1 and h1.get_text().strip():
        doc.metadata['title'] = h1.get_text().strip()
    collect_blocks(soup, doc, src=path.name, resolve_image=file_image_resolver(path.parent))
    return doc


_PDF_MIN_IMAGE_BYTES = 4096  # below this it is a rule, bullet or scan artefact


def read_pdf(path: Path, config: Optional[Dict[str, Any]] = None) -> Document:
    """Read a PDF, grouping lines into paragraphs and detecting simple headings.

    Images are collected per page and emitted before that page's text: a PDF
    records text and images as separate streams, so their true position within
    the page's flow is not recoverable.
    """
    import pypdf
    doc = Document()
    with open(path, 'rb') as f:
        reader = pypdf.PdfReader(f)
        meta = reader.metadata
        if meta:
            for key, tag in (('title', '/Title'), ('author', '/Author'), ('subject', '/Subject')):
                val = meta.get(tag)
                if val and str(val).strip():
                    doc.metadata[key] = str(val).strip()
        for number, page in enumerate(reader.pages):
            _pdf_page_images(page, number, doc)
            _pdf_page_to_blocks(page.extract_text() or '', doc)
    return doc


def _pdf_page_images(page, number: int, doc: Document) -> None:
    """Add a page's embedded images, skipping decorations and unreadable ones."""
    try:
        images = list(page.images)
    except Exception:
        return
    for index, image in enumerate(images):
        try:
            data = image.data
        except Exception:
            continue
        if not data or len(data) < _PDF_MIN_IMAGE_BYTES:
            continue
        name = f'pdf:p{number}:{index}:{image.name or "image"}'
        doc.add_image(name, data, image_format(image.name or ''))


def _pdf_is_heading(line: str) -> bool:
    if len(line) >= 60:
        return False
    if re.match(r'^(chapter|part)\s+(\d+|[ivxlcdm]+)\b', line, re.I):
        return True
    letters = [c for c in line if c.isalpha()]
    return bool(letters) and all(c.isupper() for c in letters)


def _pdf_page_to_blocks(text: str, doc: Document) -> None:
    """Split extracted page text into paragraphs, treating short caps/chapter
    lines as h1 headings."""
    para: list = []

    def flush():
        if para:
            doc.add_paragraph(' '.join(para).strip())
            para.clear()

    for raw in text.split('\n'):
        line = raw.strip()
        if not line:
            flush()
        elif _pdf_is_heading(line):
            flush()
            doc.add_heading(line, 1)
        else:
            para.append(line)
    flush()


def read_source(path: Path, config: Optional[Dict[str, Any]] = None) -> Document:
    """Read any supported source into a Document, dispatching on its extension.

    Shared by every ebook writer so a source is read in place: each hop through
    an intermediate writer costs structure and drops images. The EPUB and DOCX
    readers are imported lazily because their modules import this one.
    """
    fmt = path.suffix.lstrip('.').lower()
    if fmt == 'txt':
        return read_txt(path, config)
    if fmt in ('html', 'htm'):
        return read_html(path, config)
    if fmt in ('md', 'markdown'):
        return read_markdown(path, config)
    if fmt == 'pdf':
        return read_pdf(path, config)
    if fmt == 'epub':
        from convertext.converters.ebooks.epub import EpubConverter
        return EpubConverter()._read_epub(path, config or {})
    if fmt == 'docx':
        from convertext.converters.documents.docx import DocxConverter
        return DocxConverter()._read_docx(path, config or {})
    raise ValueError(f"Unsupported source format: {fmt}")


_HEADINGS = {'h1', 'h2', 'h3', 'h4', 'h5', 'h6'}
_SKIP = {'head', 'script', 'style', 'title', 'meta', 'link', 'noscript', 'template', 'object'}
_BLOCKS = _HEADINGS | {
    'p', 'div', 'ul', 'ol', 'dl', 'dt', 'dd', 'li', 'table', 'tr', 'td', 'th', 'tbody', 'thead',
    'tfoot', 'caption', 'blockquote', 'pre', 'section', 'article', 'aside', 'header', 'footer',
    'main', 'nav', 'figure', 'figcaption', 'center', 'address', 'hr', 'body', 'html', 'form',
    'fieldset', 'details', 'summary',
}
_TAG_FLAGS = {
    'b': 'bold', 'strong': 'bold', 'i': 'italic', 'em': 'italic', 'cite': 'italic',
    'var': 'italic', 'dfn': 'italic', 'u': 'underline', 'ins': 'underline', 's': 'strike',
    'strike': 'strike', 'del': 'strike', 'sup': 'sup', 'sub': 'sub', 'code': 'mono', 'tt': 'mono',
    'kbd': 'mono', 'samp': 'mono',
}
_RUN_FLAGS = ('bold', 'italic', 'underline', 'strike', 'sup', 'sub', 'mono')
_SHOWN_ALIGN = ('center', 'right')  # justified/left is every reader's default
_SCHEME = re.compile(r'[a-zA-Z][a-zA-Z0-9+.-]*:')
_SPACES = re.compile(r'[ \t\n\r\f]+')  # HTML whitespace only: a no-break space is content


def _tidy_runs(runs: list, pre: bool = False) -> list:
    """Collapse whitespace across runs the way a browser renders it, then merge like runs.

    Spaces at the start, at the end and around a line break vanish; a run of
    spaces spanning two runs counts once. Preformatted text keeps its spacing.
    """
    out: list = []
    last = '\n'
    for run in runs:
        text = run['text']
        if pre:
            out.append(run)
            continue
        if text == '\n':
            while out and out[-1]['text'] != '\n':
                stripped = out[-1]['text'].rstrip(' ')
                if stripped:
                    out[-1] = {**out[-1], 'text': stripped}
                    break
                out.pop()
            out.append(run)
            last = '\n'
            continue
        if last in ' \n':
            text = text.lstrip(' ')
        if text:
            out.append({**run, 'text': text})
            last = text[-1]
    if pre and out:
        out[0] = {**out[0], 'text': out[0]['text'].lstrip('\n')}
    while out and not out[-1]['text'].rstrip(' \n'):
        out.pop()
    while out and out[0]['text'] == '\n':
        out.pop(0)
    if out:
        out[-1] = {**out[-1], 'text': out[-1]['text'].rstrip(' \n' if not pre else ' \n\t')}

    merged: list = []
    for run in out:
        if not run['text']:
            continue
        if merged and {k: v for k, v in merged[-1].items() if k != 'text'} == \
                {k: v for k, v in run.items() if k != 'text'}:
            merged[-1] = {**merged[-1], 'text': merged[-1]['text'] + run['text']}
        else:
            merged.append(run)
    return merged


def _run_text(runs: list) -> str:
    return ''.join(r['text'] for r in runs)


def _is_formatted(runs: list) -> bool:
    return any(r.get(f) for r in runs for f in (*_RUN_FLAGS, 'href'))


class _BlockCollector:
    """Walk an HTML tree depth-first, turning it into Document blocks.

    Block elements (paragraphs, headings, lists, tables, containers) end the
    paragraph being built; inline elements and text accumulate into it as runs
    carrying bold/italic/underline/strike/sup/sub/monospace and links, from tags
    and CSS alike. Centred and right-aligned blocks keep their alignment. Text loose in a container becomes a paragraph of its own, so mixed
    content is never dropped. Hidden elements, comments and processing
    instructions contribute nothing.
    """

    def __init__(self, doc: Document, src: str, resolve_image, styles, carry=()):
        self.doc = doc
        self.src = src
        self.src_dir = posixpath.dirname(src)
        self.resolve_image = resolve_image
        self.styles = styles
        self.pending: list = list(carry) + ([src] if src else [])
        self.runs: list = []
        self.para: dict = {}
        self.page_break = False
        self.seen_images: set = set()

    # ── output ──

    def add_block(self, add, *args, **kwargs) -> Optional[dict]:
        """Append a block via a Document method, giving it queued anchors and flags."""
        before = len(self.doc.content)
        add(*args, **kwargs)
        if len(self.doc.content) == before:
            return None
        block = self.doc.content[-1]
        if self.pending:
            block.setdefault('anchors', []).extend(self.pending)
            self.pending.clear()
        if self.page_break:
            block['page_break'] = True
            self.page_break = False
        return block

    def flush(self) -> None:
        """Emit the paragraph built so far, if it holds any text."""
        runs = _tidy_runs(self.runs, pre=self.para.get('pre', False))
        para, self.runs, self.para = self.para, [], {}
        text = _run_text(runs)
        if not text.strip():
            return
        block = self.add_block(self.doc.add_paragraph, text,
                               runs=runs if _is_formatted(runs) else None)
        if block is not None:
            block.update(para)

    def add_image(self, img, src=None) -> None:
        if self.resolve_image is None or id(img) in self.seen_images:
            return
        self.seen_images.add(id(img))
        src = src or img.get('src')
        resolved = self.resolve_image(str(src)) if src else None
        if resolved:
            self.add_block(self.doc.add_image, *resolved)

    def add_svg_images(self, svg) -> None:
        """Images an <svg> wrapper shows (EPUB tools wrap covers and full-page art this way)."""
        for image in svg.find_all('image'):
            href = image.get('xlink:href') or image.get('href')
            if href:
                self.add_image(image, href)

    # ── tree walking ──

    def anchor_key(self, href: str) -> str:
        """Rewrite a document-relative href to the same key space as ``anchors``."""
        if not href or _SCHEME.match(href):
            return href
        href = unquote(href)  # hrefs are URIs; the paths they name are not encoded
        if href.startswith('#'):
            return f'{self.src}{href}'
        target, _, fragment = href.partition('#')
        if self.src_dir:
            target = posixpath.normpath(posixpath.join(self.src_dir, target))
        return f'{target}#{fragment}' if fragment else target

    def note_anchors(self, el) -> None:
        for attr in ('id', 'name') if el.name == 'a' else ('id',):
            value = el.get(attr)
            if value and f'{self.src}#{value}' not in self.pending:
                self.pending.append(f'{self.src}#{value}')

    def own_flags(self, el) -> dict:
        flags = self.styles.flags(el) if self.styles else {}
        tag_flag = _TAG_FLAGS.get(el.name)
        if tag_flag and tag_flag not in flags:
            flags = {**flags, tag_flag: True}
        if 'align' not in flags:
            align = 'center' if el.name == 'center' else str(el.get('align') or '').lower()
            if align in ('center', 'right', 'left', 'justify'):
                flags = {**flags, 'align': align}
        return flags

    def hidden(self, el, flags: dict) -> bool:
        return el.name in _SKIP or el.has_attr('hidden') or flags.get('hidden', False)

    def text(self, value: str, state: dict) -> None:
        if not value:
            return
        if state.get('pre'):
            value = value.replace('\r\n', '\n').replace('\r', '\n').expandtabs(8)
        else:
            value = _SPACES.sub(' ', value)
        self._append(value, state)

    def line_break(self, state: dict) -> None:
        self._append('\n', state)

    def _append(self, value: str, state: dict) -> None:
        if not self.runs:
            self.para = {k: True for k in ('quote', 'pre') if state.get(k)}
            if state.get('align') in _SHOWN_ALIGN:
                self.para['align'] = state['align']
        run = {'text': value, 'bold': state.get('bold', False), 'italic': state.get('italic', False)}
        for flag in ('underline', 'strike', 'sup', 'sub', 'mono'):
            if state.get(flag):
                run[flag] = True
        if state.get('href'):
            run['href'] = state['href']
        self.runs.append(run)

    def walk(self, node, state: dict) -> None:
        """Process a node's children: text and inline elements accumulate, blocks flush."""
        from bs4 import NavigableString, CData
        for child in node.children:
            if isinstance(child, NavigableString):
                if type(child) in (NavigableString, CData):  # not comments, PIs, doctypes
                    self.text(str(child), state)
                continue
            name = (child.name or '').lower()
            flags = self.own_flags(child)
            if self.hidden(child, flags):
                continue
            if name in _BLOCKS:
                self.block(child, name, flags, state)
                continue
            self.note_anchors(child)
            if name == 'br':
                self.line_break(state)
            elif name in ('img', 'svg'):
                self.flush()  # the text before an image stays before it
                self.add_svg_images(child) if name == 'svg' else self.add_image(child)
            else:
                inner = {**state, **{k: v for k, v in flags.items() if k in _RUN_FLAGS}}
                if name == 'a' and child.get('href'):
                    inner['href'] = self.anchor_key(str(child.get('href')))
                self.walk(child, inner)

    def inline_runs(self, el, state: dict) -> list:
        """Runs of an element read as one line of text (headings, list items, cells)."""
        saved_runs, saved_para = self.runs, self.para
        self.runs, self.para = [], {}
        self._inline(el, {**state, 'pre': False})
        runs = _tidy_runs(self.runs)
        self.runs, self.para = saved_runs, saved_para
        return runs

    def _inline(self, el, state: dict) -> None:
        from bs4 import NavigableString, CData
        for child in el.children:
            if isinstance(child, NavigableString):
                if type(child) in (NavigableString, CData):
                    self.text(str(child), state)
                continue
            name = (child.name or '').lower()
            flags = self.own_flags(child)
            if self.hidden(child, flags):
                continue
            self.note_anchors(child)
            if name == 'br' or (name in _BLOCKS and self.runs):
                self.line_break(state)
            if name == 'img':
                self.add_image(child)
            elif name == 'svg':
                self.add_svg_images(child)
            elif name != 'br':
                inner = {**state, **{k: v for k, v in flags.items() if k in _RUN_FLAGS}}
                if name == 'a' and child.get('href'):
                    inner['href'] = self.anchor_key(str(child.get('href')))
                self._inline(child, inner)

    def block(self, el, name: str, flags: dict, state: dict) -> None:
        self.flush()
        if flags.get('break_before'):
            self.page_break = True
        self.note_anchors(el)
        inherited = {**state, **{k: v for k, v in flags.items() if k in _RUN_FLAGS}}
        if 'align' in flags:
            inherited['align'] = flags['align']

        if name in _HEADINGS:
            runs = self.inline_runs(el, inherited)
            text = _run_text(runs)
            block = self.add_block(self.doc.add_heading, text, int(name[1])) if text else None
            if block is not None and _is_formatted(runs):
                block['runs'] = runs
            if block is not None and inherited.get('align') in _SHOWN_ALIGN:
                block['align'] = inherited['align']
        elif name in ('ul', 'ol'):
            self.list_block(el, name, inherited)
        elif name == 'table':
            self.table_block(el, inherited)
        elif name == 'pre':
            self.walk(el, {**inherited, 'pre': True})
        elif name == 'hr':
            self.add_block(self.doc.add_rule)
        else:
            if name == 'blockquote':
                inherited['quote'] = True
            self.walk(el, inherited)
        self.flush()
        if flags.get('break_after'):
            self.page_break = True

    def list_block(self, el, name: str, state: dict) -> None:
        items, item_runs = [], []
        entries = el.find_all('li', recursive=False) or [
            li for li in el.find_all('li') if li.find_parent(['ul', 'ol']) is el]
        for li in entries:
            flags = self.own_flags(li)
            if self.hidden(li, flags):
                continue
            self.note_anchors(li)
            runs = self.inline_runs(li, {**state, **{k: v for k, v in flags.items() if k in _RUN_FLAGS}})
            if _run_text(runs).strip():
                items.append(_run_text(runs))
                item_runs.append(runs)
        block = self.add_block(self.doc.add_list, items, ordered=(name == 'ol')) if items else None
        if block is not None and any(_is_formatted(r) for r in item_runs):
            block['item_runs'] = item_runs

    def table_block(self, el, state: dict) -> None:
        rows: List[List[str]] = []
        header_row = False
        for tr in el.find_all('tr'):
            if tr.find_parent('table') is not el or self.hidden(tr, self.own_flags(tr)):
                continue
            cells = [_run_text(self.inline_runs(c, state)) for c in tr.find_all(['td', 'th'], recursive=False)
                     if not self.hidden(c, self.own_flags(c))]
            if any(cells):
                if not rows:
                    header_row = tr.find('th', recursive=False) is not None
                rows.append(cells)
        if rows:
            if header_row:
                self.add_block(self.doc.add_table, rows=rows[1:], headers=rows[0])
            else:
                self.add_block(self.doc.add_table, rows=rows)


def collect_blocks(soup, doc: Document, src: str = '', resolve_image=None,
                   load_stylesheet=None, carry=()) -> list:
    """Append content blocks from a parsed HTML tree; return anchors left unplaced.

    Captures headings, paragraphs (as runs carrying bold/italic/underline/
    strike/sup/sub/monospace and ``href``, whether set by tags or by CSS),
    alignment, lists, tables, blockquotes, rules and preformatted text.
    ``<br>`` becomes a ``\\n`` inside the text; source whitespace collapses as a
    browser would render it.

    ``src`` names the source document so element ids become ``anchors`` on the
    block that contains them, letting ebook writers resolve internal links; the
    first block also carries ``src`` itself. ``resolve_image`` maps an <img> src
    to ``(name, data, format)`` (or None). ``load_stylesheet`` maps a <link>
    href to CSS text (or None) so class-based formatting is honoured.

    Anchors after the last block (an empty chapter file, an id at the very end)
    are returned; pass them as ``carry`` to the next document so they land on
    its first block instead of vanishing.
    """
    from convertext.converters.css import Styles, parse_stylesheet
    sheets = []
    for el in soup.find_all(['link', 'style']):
        if el.name == 'style':
            sheets.append(parse_stylesheet(el.get_text()))
        elif load_stylesheet and 'stylesheet' in (el.get('rel') or []) and el.get('href'):
            css = load_stylesheet(str(el.get('href')))
            if css:
                sheets.append(parse_stylesheet(css))

    collector = _BlockCollector(doc, src, resolve_image, Styles(sheets), carry)
    # The whole tree, not just <body>: malformed pages and KF8 text keep content
    # outside it, and TOC entries often target the body's own id.
    collector.walk(soup, {})
    collector.flush()
    return collector.pending
