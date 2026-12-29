"""DOCX format converter."""

from pathlib import Path
from typing import Any, Dict, List

import docx
from docx.oxml.ns import qn

from convertext.converters.utils import escape_html
from convertext.converters.base import BaseConverter, Document
from convertext.converters.readers import image_format

class DocxConverter(BaseConverter):
    """DOCX/DOC format converter."""

    @property
    def input_formats(self) -> List[str]:
        return ['docx', 'doc']

    @property
    def output_formats(self) -> List[str]:
        return ['txt', 'html', 'md']

    def convert(self, source_path: Path, target_path: Path, config: Dict[str, Any]) -> bool:
        """Convert DOCX to target format."""
        doc = self._read_docx(source_path, config)
        self._apply_metadata_overrides(doc, source_path, config)

        target_fmt = target_path.suffix.lstrip('.').lower()
        if target_fmt == 'txt':
            return self._write_txt(doc, target_path)
        elif target_fmt == 'html':
            return self._write_html(doc, target_path)
        elif target_fmt == 'md':
            return self._write_md(doc, target_path)

        return False

    def _read_docx(self, path: Path, config: Dict[str, Any]) -> Document:
        """Read DOCX into a Document, in body order: paragraphs, lists, tables and images."""
        from docx.table import Table
        doc = Document()
        docx_doc = docx.Document(str(path))

        core = docx_doc.core_properties
        doc.metadata = {'title': core.title or '', 'author': core.author or '',
                        'subject': core.subject or ''}
        if core.language:
            doc.metadata['language'] = core.language

        numbering = _numbering(docx_doc)
        items: List[list] = []
        ordered = False
        page_break = False

        def add(block_adder, *args, **kwargs):
            nonlocal page_break
            block_adder(*args, **kwargs)
            if page_break:
                doc.content[-1]['page_break'] = True
                page_break = False

        def flush_list():
            if items:
                add(doc.add_list, [_runs_text(r) for r in items], ordered=ordered)
                if any(_formatted(r) for r in items):
                    doc.content[-1]['item_runs'] = [list(r) for r in items]
                items.clear()

        for item in docx_doc.iter_inner_content():
            if isinstance(item, Table):
                flush_list()
                rows = _table_rows(item)
                if rows:
                    add(doc.add_table, rows=rows[1:], headers=rows[0] if len(rows) > 1 else None)
                continue

            para = item
            where = _page_break(para)
            if where == 'before':
                page_break = True
            for name, data in _para_images(para, docx_doc.part):
                flush_list()
                add(doc.add_image, name, data, image_format(name))

            runs = _para_runs(para)
            text = _runs_text(runs)
            style = para.style.name if para.style is not None else ''
            kind = _list_kind(para, style, numbering)
            if kind is not None and text:
                if items and kind != ordered:
                    flush_list()
                ordered = kind
                items.append(runs)
            elif text:
                flush_list()
                level = _heading_level(style)
                if level:
                    add(doc.add_heading, text, level)
                else:
                    add(doc.add_paragraph, text, runs=runs if _formatted(runs) else None)
            if where == 'after':
                flush_list()
                page_break = True

        flush_list()
        return doc

    def _write_txt(self, doc: Document, path: Path) -> bool:
        """Write Document to plain text."""
        with open(path, 'w', encoding='utf-8') as f:
            if doc.metadata.get('title'):
                f.write(doc.metadata['title'] + '\n')
                f.write('=' * len(doc.metadata['title']) + '\n\n')

            for block in doc.content:
                if block['type'] in ['text', 'paragraph']:
                    f.write(block['data'] + '\n\n')
                elif block['type'] == 'heading':
                    f.write('\n' + block['data'].upper() + '\n')
                    f.write('-' * len(block['data']) + '\n\n')
        return True

    def _write_html(self, doc: Document, path: Path) -> bool:
        """Write Document to HTML."""
        html_parts = [
            '<!DOCTYPE html>',
            '<html>',
            '<head>',
            '<meta charset="utf-8">',
        ]

        if doc.metadata.get('title'):
            html_parts.append(f"<title>{escape_html(doc.metadata['title'])}</title>")
        else:
            html_parts.append('<title>Document</title>')

        html_parts.append('</head>')
        html_parts.append('<body>')

        for block in doc.content:
            if block['type'] == 'paragraph':
                html_parts.append(f"<p>{escape_html(block['data'])}</p>")
            elif block['type'] == 'heading':
                level = block['level']
                html_parts.append(f"<h{level}>{escape_html(block['data'])}</h{level}>")

        html_parts.append('</body>')
        html_parts.append('</html>')

        with open(path, 'w', encoding='utf-8') as f:
            f.write('\n'.join(html_parts))

        return True

    def _write_md(self, doc: Document, path: Path) -> bool:
        """Write Document to Markdown."""
        with open(path, 'w', encoding='utf-8') as f:
            if doc.metadata.get('title'):
                f.write(f"# {doc.metadata['title']}\n\n")
            if doc.metadata.get('author'):
                f.write(f"**Author:** {doc.metadata['author']}\n\n")

            for block in doc.content:
                if block['type'] == 'paragraph':
                    f.write(block['data'] + '\n\n')
                elif block['type'] == 'heading':
                    f.write('#' * block['level'] + ' ' + block['data'] + '\n\n')
        return True


# ── DOCX source helpers ───────────────────────────────────────────────────────

_DRAWING_NS = {'a': 'http://schemas.openxmlformats.org/drawingml/2006/main'}
_EMBED_ATTR = ('{http://schemas.openxmlformats.org/officeDocument/2006/relationships}'
               'embed')

def _para_images(para, part):
    """(name, data) of images embedded in a paragraph, in the order they appear in it."""
    for blip in para._p.findall('.//a:blip', _DRAWING_NS):
        rel_id = blip.get(_EMBED_ATTR)
        if not rel_id:
            continue  # a linked, not embedded, picture: there are no bytes to carry
        try:
            image_part = part.related_parts[rel_id]
        except KeyError:
            continue
        yield str(image_part.partname), image_part.blob


def _numbering(docx_doc):
    try:
        return docx_doc.part.numbering_part.element
    except (KeyError, NotImplementedError):
        return None


def _list_kind(para, style: str, numbering):
    """None for an ordinary paragraph, else whether the list item is numbered."""
    p_pr = para._p.pPr
    num_pr = p_pr.numPr if p_pr is not None else None
    if num_pr is None and not style.startswith('List'):
        return None
    if 'Number' in style or 'Bullet' in style:
        return 'Number' in style
    if num_pr is None or num_pr.numId is None or numbering is None:
        return False
    level = num_pr.ilvl.val if num_pr.ilvl is not None else 0
    abstract = numbering.xpath(f'./w:num[@w:numId="{num_pr.numId.val}"]/w:abstractNumId/@w:val')
    formats = numbering.xpath(f'./w:abstractNum[@w:abstractNumId="{abstract[0]}"]/w:lvl[@w:ilvl="{level}"]'
                              f'/w:numFmt/@w:val') if abstract else []
    return bool(formats) and formats[0] not in ('bullet', 'none')


def _heading_level(style: str) -> int:
    if style == 'Title':
        return 1
    if style.startswith('Heading'):
        number = style[len('Heading'):].strip()
        return int(number) if number.isdigit() else 1
    return 0


def _page_break(para):
    """'before' or 'after' the paragraph's text when it forces a new page, else None."""
    if para.paragraph_format.page_break_before:
        return 'before'
    seen_text = False
    for el in para._p.iter(qn('w:t'), qn('w:br')):
        if el.tag == qn('w:t'):
            seen_text = seen_text or bool(el.text)
        elif el.get(qn('w:type')) == 'page':
            return 'after' if seen_text else 'before'
    return None


def _run(run, href=None) -> dict:
    font = run.font
    out = {'text': run.text, 'bold': bool(run.bold), 'italic': bool(run.italic)}
    for key, value in (('underline', run.underline), ('strike', font.strike),
                       ('sup', font.superscript), ('sub', font.subscript)):
        if value:
            out[key] = True
    if href:
        out['href'] = href
    return out


def _para_runs(para) -> list:
    """The paragraph's runs, hyperlinked text included, trimmed at both ends."""
    from docx.text.hyperlink import Hyperlink
    runs = []
    for item in para.iter_inner_content():
        if isinstance(item, Hyperlink):
            runs += [_run(r, item.url if item.address else None) for r in item.runs]
        else:
            runs.append(_run(item))
    runs = [r for r in runs if r['text']]
    while runs and not runs[0]['text'].strip():
        runs.pop(0)
    while runs and not runs[-1]['text'].strip():
        runs.pop()
    if runs:
        runs[0] = {**runs[0], 'text': runs[0]['text'].lstrip()}
        runs[-1] = {**runs[-1], 'text': runs[-1]['text'].rstrip()}
    return runs


def _runs_text(runs: list) -> str:
    return ''.join(r['text'] for r in runs)


def _formatted(runs: list) -> bool:
    return any(value is True or key == 'href' for r in runs for key, value in r.items())


def _table_rows(table) -> List[List[str]]:
    """Cell text per row; a merged cell counts once, not once per grid column it spans."""
    rows = []
    for row in table.rows:
        cells, seen = [], set()
        for cell in row.cells:
            if id(cell._tc) not in seen:
                seen.add(id(cell._tc))
                cells.append(cell.text.strip())
        if any(cells):
            rows.append(cells)
    return rows
