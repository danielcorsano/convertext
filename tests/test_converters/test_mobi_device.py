"""MOBI device-compatibility and source-fidelity regressions (2026-12-27 audit).

Locks the record layout a Kindle navigates by (4096-byte records, multibyte
overlap and TBS trailers, hex NCX identifiers) to the encoding verified
byte-for-byte against Calibre's MOBI output, and the reader fixes that stopped
formatting, line breaks and chapter structure being lost.
"""

import struct
import tempfile
import zipfile
from io import BytesIO
from pathlib import Path

from convertext.converters.base import Document
from convertext.converters.ebooks import mobi as M
from convertext.converters.ebooks.azw3 import Azw3Converter, _prepare_image_records, _to_jpeg
from convertext.converters.ebooks.epub import EpubConverter
from convertext.converters.ebooks.palmdoc import (
    palmdoc_compress, palmdoc_decompress, strip_trailing_entries,
)

EPUB = Path(__file__).resolve().parents[2] / 'test_files' / 'test.epub'


def _records(path: Path) -> list:
    data = path.read_bytes()
    count = struct.unpack('>H', data[76:78])[0]
    offsets = [struct.unpack('>I', data[78 + 8 * i:82 + 8 * i])[0] for i in range(count)] + [len(data)]
    return [data[offsets[i]:offsets[i + 1]] for i in range(count)]


def _header(rec0: bytes) -> dict:
    return {'text_length': struct.unpack('>I', rec0[4:8])[0],
            'num_text': struct.unpack('>H', rec0[8:10])[0],
            'locale': struct.unpack('>I', rec0[0x5C:0x60])[0],
            'extra_flags': struct.unpack('>H', rec0[0xF2:0xF4])[0],
            'indx': struct.unpack('>I', rec0[0xF4:0xF8])[0]}


def _exth(rec0: bytes) -> dict:
    i = rec0.find(b'EXTH')
    pos, out = i + 12, {}
    for _ in range(struct.unpack('>I', rec0[i + 8:i + 12])[0]):
        code, length = struct.unpack('>II', rec0[pos:pos + 8])
        out[code] = rec0[pos + 8:pos + length]
        pos += length
    return out


def _jpeg(color=(90, 120, 160)) -> bytes:
    from PIL import Image
    buf = BytesIO()
    Image.new('RGB', (64, 48), color).save(buf, 'JPEG')
    return buf.getvalue()


def _write(doc: Document, directory: str) -> Path:
    out = Path(directory) / 'book.mobi'
    assert M._write_mobi(doc, out) is True
    return out


def _epub(directory: str, chapters: dict, css: str = '', toc: list = (), metadata: str = '',
          manifest: str = '', guide: str = '', files: dict = None) -> Path:
    """Package XHTML bodies (name -> body markup) as an EPUB, in the given order."""
    path = Path(directory) / 'book.epub'
    items = ''.join(f'<item id="c{i}" href="{n}" media-type="application/xhtml+xml"/>'
                    for i, n in enumerate(chapters))
    spine = ''.join(f'<itemref idref="c{i}"/>' for i in range(len(chapters)))
    points = ''.join(f'<navPoint id="n{i}"><navLabel><text>{label}</text></navLabel>'
                     f'<content src="{src}"/></navPoint>' for i, (label, src) in enumerate(toc))
    with zipfile.ZipFile(path, 'w') as zf:
        zf.writestr('mimetype', 'application/epub+zip')
        zf.writestr('META-INF/container.xml', '<?xml version="1.0"?><container version="1.0" '
                    'xmlns="urn:oasis:names:tc:opendocument:xmlns:container"><rootfiles>'
                    '<rootfile full-path="OEBPS/content.opf" '
                    'media-type="application/oebps-package+xml"/></rootfiles></container>')
        zf.writestr('OEBPS/content.opf', '<?xml version="1.0"?><package '
                    'xmlns="http://www.idpf.org/2007/opf" version="2.0"><metadata '
                    'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:opf="http://www.idpf.org/2007/opf">'
                    f'{metadata or "<dc:title>T</dc:title>"}<dc:language>it</dc:language></metadata>'
                    '<manifest><item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>'
                    f'<item id="css" href="style.css" media-type="text/css"/>{items}{manifest}</manifest>'
                    f'<spine toc="ncx">{spine}</spine>{guide}</package>')
        zf.writestr('OEBPS/toc.ncx', '<?xml version="1.0"?><ncx '
                    f'xmlns="http://www.daisy.org/z3986/2005/ncx/"><navMap>{points}</navMap></ncx>')
        zf.writestr('OEBPS/style.css', css)
        for name, data in (files or {}).items():
            zf.writestr(f'OEBPS/{name}', data)
        for name, body in chapters.items():
            zf.writestr(f'OEBPS/{name}', '<?xml version="1.0" encoding="utf-8"?>\r\n<html '
                        'xmlns="http://www.w3.org/1999/xhtml"><head><title>x</title>'
                        '<link href="style.css" rel="stylesheet" type="text/css"/></head>\r\n'
                        f'<body>{body}</body></html>')
    return path


# ── Record layout: what the Kindle navigates by ───────────────────────────────

def _split_doc() -> Document:
    """Two-byte text offset so that the first record boundary falls inside a character."""
    for prefix in ('', 'x'):
        doc = Document()
        doc.add_heading('Uno', 1)
        doc.add_paragraph(prefix + 'è' * 5000)
        doc.add_heading('Due', 1)
        doc.add_paragraph('ò' * 5000)
        if (M._doc_to_html(doc)[0].encode('utf-8')[4096] & 0xC0) == 0x80:
            return doc
    raise AssertionError('no prefix splits a character')


def test_text_records_are_4096_bytes_and_carry_the_split_character():
    doc = _split_doc()
    with tempfile.TemporaryDirectory() as d:
        records = _records(_write(doc, d))
        head = _header(records[0])
        assert head['extra_flags'] == 0b11
        texts, overlaps = [], []
        for rec in records[1:1 + head['num_text']]:
            tbs_size = rec[-1] & 0x7F
            body = rec[:-tbs_size]
            count = body[-1] & 3
            overlaps.append(body[-1 - count:-1])
            texts.append(palmdoc_decompress(strip_trailing_entries(rec, head['extra_flags'])))
        assert all(len(t) == 4096 for t in texts[:-1])
        raw = b''.join(texts)
        assert len(raw) == head['text_length']
        raw.decode('utf-8')
        split = [i for i, t in enumerate(texts[:-1]) if (raw[(i + 1) * 4096] & 0xC0) == 0x80]
        assert split, 'the sample must exercise a split character'
        for i in split:
            assert overlaps[i] == raw[(i + 1) * 4096:(i + 1) * 4096 + len(overlaps[i])]
            (texts[i] + overlaps[i])[-2:].decode('utf-8')


def test_tbs_encodes_the_four_calibre_cases():
    chapters = [{'offset': 100, 'length': 1000}, {'offset': 1100, 'length': 1000},
                {'offset': 2100, 'length': 5000}]
    assert M._record_tbs(chapters, 0) == b'\x86\x80\x03'      # first present + count
    assert M._record_tbs(chapters, 4096) == b'\x92\x80'       # one entry only ending
    assert M._record_tbs([{'offset': 0, 'length': 20000}], 4096) == b'\x83\x80\x80'  # spans
    assert M._record_tbs([{'offset': 9000, 'length': 100}], 0) == b''               # none yet
    assert M._trailing_entry(b'\x86\x80\x03') == b'\x86\x80\x03\x84'


def test_ncx_identifiers_are_even_length_hex():
    assert [M._hex_ident(n) for n in (0, 9, 10, 41, 255, 256)] == \
        [b'00', b'09', b'0A', b'29', b'FF', b'0100']


def test_large_toc_splits_into_valid_index_records():
    entries = [{'label': f'Section {n} of a long reference book', 'offset': n * 10, 'length': 10}
               for n in range(6000)]
    records = M._build_ncx_index(entries)
    header = records[0]
    data_count = struct.unpack('>I', header[24:28])[0]
    cncx_count = struct.unpack('>I', header[52:56])[0]
    assert data_count > 1 and len(records) == 1 + data_count + cncx_count
    assert struct.unpack('>I', header[36:40])[0] == 6000
    assert all(len(r) < 0x10000 for r in records)
    cncx = records[1 + data_count:]
    seen = 0
    for rec in records[1:1 + data_count]:
        idxt, count = struct.unpack('>II', rec[20:28])
        for i in range(count):
            pos = struct.unpack('>H', rec[idxt + 4 + 2 * i:idxt + 6 + 2 * i])[0]
            ident = rec[pos + 1:pos + 1 + rec[pos]]
            assert int(ident, 16) == seen
            q, values = pos + 2 + rec[pos], []
            while len(values) < 4:
                v = 0
                while True:
                    b = rec[q]; q += 1
                    v = (v << 7) | (b & 0x7F)
                    if b & 0x80:
                        break
                values.append(v)
            label_rec, label_pos = cncx[values[2] >> 16], values[2] & 0xFFFF
            length = label_rec[label_pos] & 0x7F
            assert label_rec[label_pos + 1:label_pos + 1 + length].decode() == entries[seen]['label']
            seen += 1
    assert seen == 6000


def test_compressed_matches_never_overlap_their_output():
    data = (b'aaaaaaaaaaaaaaaaaaaaaaaaaaaa <p>abcabcabcabcabc</p> ' * 40)[:4096]
    packed = palmdoc_compress(data)
    out, i = bytearray(), 0
    while i < len(packed):  # a decoder that copies each match in one slice, like memmove
        c = packed[i]; i += 1
        if 1 <= c <= 8:
            out += packed[i:i + c]; i += c
        elif c < 0x80:
            out.append(c)
        elif c >= 0xC0:
            out += bytes([0x20, c ^ 0x80])
        else:
            pair = (c << 8) | packed[i]; i += 1
            dist, length = (pair >> 3) & 0x7FF, (pair & 7) + 3
            start = len(out) - dist
            out += out[start:start + length]
    assert bytes(out) == data


def test_header_matches_calibre_and_follows_the_language():
    doc = Document()
    doc.metadata.update({'title': 'T', 'language': 'it'})
    doc.add_paragraph('"Ciao", disse.')
    with tempfile.TemporaryDirectory() as d:
        records = _records(_write(doc, d))
        rec0 = records[0]
        assert _header(rec0)['locale'] == 0x10
        assert struct.unpack('>I', rec0[0x80:0x84])[0] == 0x50
        assert 125 not in _exth(rec0)  # a KF8 resource count has no place in MOBI6
        assert _header(rec0)['extra_flags'] == 0b01  # no TOC, so no TBS


def test_cover_page_image_reuses_the_cover_record():
    cover = _jpeg()
    doc = Document()
    doc.images['cover'] = {'data': cover, 'format': 'jpg'}
    doc.add_image('Images/cover.jpg', cover, 'jpg')
    doc.add_image('Images/plate.jpg', _jpeg((10, 200, 10)), 'jpg')
    records, cover_off, thumb_off, recindex = _prepare_image_records(doc, inline=True)
    assert len(records) == 3  # cover, thumbnail, plate: the cover is stored once
    assert recindex['Images/cover.jpg'] == cover_off + 1
    assert recindex['Images/plate.jpg'] == 3


def test_transparent_png_flattens_onto_white():
    from PIL import Image
    buf = BytesIO()
    Image.new('RGBA', (8, 8), (0, 0, 0, 0)).save(buf, 'PNG')
    assert Image.open(BytesIO(_to_jpeg(buf.getvalue(), (100, 100), 90))).getpixel((0, 0)) > (240, 240, 240)


def test_mobi_reader_strips_trailers_and_reads_every_paragraph():
    doc = EpubConverter()._read_epub(EPUB, {})
    with tempfile.TemporaryDirectory() as d:
        back = Azw3Converter()._read_azw3(_write(doc, d), {})
    source = [b['data'] for b in doc.content if b['type'] == 'paragraph']
    read = {b['data'] for b in back.content if b['type'] == 'paragraph'}
    assert source and all(p in read for p in source)


# ── Reader: formatting, line breaks and structure from real EPUB markup ───────

CSS = '.i { font-style: italic } .b { font-weight: bold } .gone { display: none }' \
      ' @media amzn-kf8 { .i { font-style: normal } }'


def _read(chapters, css=CSS, toc=(), **package):
    with tempfile.TemporaryDirectory() as d:
        return EpubConverter()._read_epub(_epub(d, chapters, css, toc, **package), {})


def test_css_classes_and_sup_reach_the_runs():
    doc = _read({'c.xhtml': '<p>A <span class="i">fellonia</span> and <span class="b">bold</span>'
                            '<sup><a href="#n1">1</a></sup></p><p id="n1">Note</p>'})
    runs = doc.content[0]['runs']
    assert {'text': 'fellonia', 'bold': False, 'italic': True} in runs
    assert any(r['text'] == 'bold' and r['bold'] for r in runs)
    assert any(r['text'] == '1' and r.get('sup') and r.get('href') == 'OEBPS/c.xhtml#n1' for r in runs)


def test_line_breaks_survive_and_source_whitespace_collapses():
    doc = _read({'c.xhtml': '<p class="p">Quest\u2019opera \u00e8 protetta<br />\r\n'
                            '    dalla legge</p><p>one\r\n   two</p>'})
    assert doc.content[0]['data'] == 'Quest\u2019opera \u00e8 protetta\ndalla legge'
    assert doc.content[1]['data'] == 'one two'
    html, _, _ = M._doc_to_html(doc)
    assert 'protetta<br/>dalla legge' in html and '\r' not in html


def test_hidden_content_comments_and_processing_instructions_are_dropped():
    doc = _read({'c.xhtml': '<p>shown <?dp n="14" folio="18" ?>text<!-- note --></p>'
                            '<p class="gone">class hidden</p><p style="color:white; display:none">'
                            'inline hidden</p><ol hidden=""><li>page list</li></ol>'})
    assert [b['data'] for b in doc.content] == ['shown text']


def test_mixed_content_and_blockquotes_keep_every_paragraph():
    doc = _read({'c.xhtml': '<div>Loose text<p>Inside</p>tail text</div>'
                            '<blockquote><p>First</p><p>Second</p></blockquote>'})
    assert [b['data'] for b in doc.content] == ['Loose text', 'Inside', 'tail text', 'First', 'Second']
    assert [bool(b.get('quote')) for b in doc.content] == [False, False, False, True, True]


def test_every_spine_document_starts_a_page_without_duplicate_headings():
    chapters = {'c1.xhtml': '<h1><a href="toc.xhtml">Chapter 1</a><a id="t1"></a></h1><p>One.</p>',
                'c2.xhtml': '<h1 class="title-chapter">DUE</h1><p>Two.</p>',
                'c3.xhtml': '<p>Three, with no heading.</p>'}
    toc = [('Parte', 'c1.xhtml#t1'), ('Due', 'c2.xhtml')]
    doc = _read(chapters, toc=toc)
    assert doc.content[0]['type'] == 'heading' and 'OEBPS/c1.xhtml#t1' in doc.content[0]['anchors']
    html, entries, _ = M._doc_to_html(doc)
    assert '<mbp:pagebreak/>\n<h1>DUE</h1>' in html
    assert '<mbp:pagebreak/>\n<p>Three, with no heading.</p>' in html
    assert html.count('<mbp:pagebreak/>') == 3  # two chapter starts and the generated contents
    assert html.count('Chapter 1') == 1
    assert [e['label'] for e in entries] == ['Parte', 'Due']


def test_broken_toc_targets_fall_back_to_documents_then_headings():
    chapters = {'c1.xhtml': '<h1>One</h1><p>a</p>', 'c2.xhtml': '<h1>Two</h1><p>b</p>'}
    doc = _read(chapters, toc=[('First', 'c1.xhtml#Table'), ('Second', 'c2.xhtml#Table')])
    assert [e['label'] for e in M._doc_to_html(doc)[1]] == ['First', 'Second']  # document starts
    doc = _read(chapters, toc=[(f'Chapter {n}', 'c1.xhtml#Table') for n in (1, 2, 3)])
    assert [e['label'] for e in M._doc_to_html(doc)[1]] == ['One', 'Two']  # one place: headings


def test_list_item_links_resolve_to_filepos():
    doc = _read({'toc.xhtml': '<h2>Table of Contents</h2><ul><li><a href="c1.xhtml#s">Start</a></li></ul>',
                 'c1.xhtml': '<h2 id="s">Start</h2><p>Body.</p>'},
                toc=[('Table of Contents', 'toc.xhtml'), ('Start', 'c1.xhtml#s')])
    html, _, _ = M._doc_to_html(doc)
    target = html.index('<h2>Start</h2>')
    assert f'<li><a filepos={target:010d}>Start</a></li>' in html


def test_pdf_writer_escapes_markup_in_text(tmp_path):
    from convertext.converters.documents.to_pdf import ToPdfConverter
    page = tmp_path / 'notes.html'
    page.write_text('<html><body><p>app&lt;a&gt;iono &amp; 3 &lt; 4</p></body></html>')
    out = tmp_path / 'notes.pdf'
    assert ToPdfConverter().convert(page, out, {}) is True
    assert out.read_bytes()[:4] == b'%PDF'


# ── 2026-12-27 second pass: sources, markup, navigation, robustness ──────────

def test_alignment_monospace_and_descendant_rules_use_each_formats_vocabulary():
    css = 'p.c { text-align: center } .mono p { font-family: Consolas, monospace } div.r > p { text-align: right }'
    doc = _read({'c.xhtml': '<p class="c">Centred</p><div class="mono"><section><p>code</p></section></div>'
                            '<div class="r"><p>right</p></div><center>old</center><p>say <code>spell</code></p>'
                            '<p>x <s>gone</s></p>'}, css=css)
    from convertext.converters.ebooks.htmlbuild import block_to_html
    mobi = [block_to_html(b, legacy=True) for b in doc.content]
    epub = [block_to_html(b) for b in doc.content]
    assert mobi[:4] == ['<p align="center">Centred</p>', '<p><tt>code</tt></p>',
                        '<p align="right">right</p>', '<p align="center">old</p>']
    assert mobi[4:] == ['<p>say <tt>spell</tt></p>', '<p>x <strike>gone</strike></p>']
    assert epub[0] == '<p style="text-align: center">Centred</p>'
    assert epub[4:] == ['<p>say <code>spell</code></p>', '<p>x <s>gone</s></p>']


def test_at_sign_inside_a_value_does_not_swallow_the_next_rule():
    doc = _read({'c.xhtml': '<p><span class="i">slanted</span></p>'},
                css='.bg { background: url(art@2x.png) } .i { font-style: italic }')
    assert doc.content[0]['runs'][0]['italic'] is True


def test_image_keeps_its_place_in_the_paragraph_and_svg_images_are_read():
    files = {'a.jpg': _jpeg(), 'b.jpg': _jpeg((10, 200, 10))}
    doc = _read({'c.xhtml': '<p>before <img src="a.jpg"/> after</p>'
                            '<svg xmlns:xlink="http://www.w3.org/1999/xlink"><image xlink:href="b.jpg"/></svg>'},
                files=files)
    assert [(b['type'], b.get('data') or b.get('name')) for b in doc.content] == [
        ('paragraph', 'before'), ('image', 'OEBPS/a.jpg'), ('paragraph', 'after'), ('image', 'OEBPS/b.jpg')]


def test_anchor_on_an_empty_document_lands_on_the_next_one():
    doc = _read({'part.xhtml': '<div id="p1"></div>', 'c1.xhtml': '<p>Chapter text.</p>'},
                toc=[('Part One', 'part.xhtml#p1'), ('Chapter', 'c1.xhtml')])
    assert {'OEBPS/part.xhtml', 'OEBPS/part.xhtml#p1', 'OEBPS/c1.xhtml'} <= set(doc.content[0]['anchors'])
    _, entries, _ = M._doc_to_html(doc)
    assert [e['label'] for e in entries] == ['Part One']  # both resolve to one offset


def test_guide_landmarks_give_the_contents_page_and_start_of_text():
    guide = ('<guide><reference type="toc" href="contents.xhtml"/>'
             '<reference type="text" href="c1.xhtml#start"/></guide>')
    doc = _read({'cover.xhtml': '<p>Cover</p>', 'contents.xhtml': '<p><a href="c1.xhtml#start">One</a></p>',
                 'c1.xhtml': '<h1 id="start">One</h1><p>Text.</p>'},
                toc=[('One', 'c1.xhtml#start')], guide=guide)
    html, _, start = M._doc_to_html(doc)
    assert html.encode()[start:].startswith(b'<h1>One</h1>')
    contents = html.encode().index(b'<p><a filepos')
    assert f'<reference type="toc" title="Table of Contents" filepos={contents:010d} />' in html
    assert f'<reference type="text" title="Beginning" filepos={start:010d} />' in html
    assert 'Indice' not in html  # the book's own page is used, none generated


def test_generated_contents_page_speaks_the_books_language():
    doc = _read({'c1.xhtml': '<h1>Uno</h1><p>a</p>', 'c2.xhtml': '<h1>Due</h1><p>b</p>'},
                toc=[('Uno', 'c1.xhtml'), ('Due', 'c2.xhtml')])
    assert '<h1>Indice</h1>' in M._doc_to_html(doc)[0]


def test_metadata_keeps_every_author_and_drops_other_roles():
    metadata = ('<dc:title>\n  Republic \n</dc:title><dc:creator opf:role="aut">Plato</dc:creator>'
                '<dc:creator opf:role="trl">Robin Waterfield</dc:creator><dc:creator>Co Author</dc:creator>'
                '<dc:description>&lt;p&gt;A &lt;b&gt;dialogue&lt;/b&gt;&lt;/p&gt;</dc:description>')
    manifest = '<item id="img1" href="Images/Cover.jpg" media-type="image/jpeg"/>'
    doc = _read({'c.xhtml': '<p>x</p>'}, metadata=metadata, manifest=manifest,
                files={'Images/Cover.jpg': _jpeg()})
    assert doc.metadata['title'] == 'Republic'
    assert doc.metadata['author'] == 'Plato & Co Author'
    assert doc.metadata['description'] == 'A dialogue'
    assert doc.images['cover']['data'] == _jpeg()  # found by name without a cover meta


def test_text_that_spells_a_placeholder_does_not_shift_links():
    doc = _read({'c.xhtml': '<p>raw filepos=0000000000 text</p><p><a href="#t">jump</a></p><p id="t">target</p>'})
    html, _, _ = M._doc_to_html(doc)
    assert 'raw filepos=0000000000 text' in html
    target = html.index('<p>target</p>')
    assert f'<a filepos={target:010d}>jump</a>' in html


def test_web_links_survive_and_unknown_targets_stay_text():
    doc = _read({'c.xhtml': '<p><a href="https://example.org/a?b=1&amp;c=2">site</a> '
                            '<a href="mailto:x@example.org">mail</a> <a href="gone.xhtml">dead</a></p>'})
    html = M._doc_to_html(doc)[0]
    assert '<a href="https://example.org/a?b=1&amp;c=2">site</a>' in html
    assert '<a href="mailto:x@example.org">mail</a>' in html
    assert 'dead' in html and 'gone.xhtml' not in html


def test_control_characters_and_lone_surrogates_never_reach_the_file():
    doc = Document()
    doc.metadata.update({'title': 'Bad\x0cTitle\ud800', 'author': ''})
    doc.add_paragraph('form\x0cfeed and \ud835 half and \x00nul')
    with tempfile.TemporaryDirectory() as d:
        records = _records(_write(doc, d))
    rec0 = records[0]
    assert _exth(rec0)[503] == b'BadTitle' and 100 not in _exth(rec0)
    text = palmdoc_decompress(strip_trailing_entries(records[1], _header(rec0)['extra_flags']))
    assert b'formfeed and  half and nul' in text


def test_chapter_title_check_respects_word_boundaries():
    assert M._same_title('Chapter One', 'chapter one')
    assert M._same_title('IV', 'IV. The Return')
    assert not M._same_title('It was a dark night', 'I')
    assert not M._same_title('Chapter 10', 'Chapter 1')


def test_books_without_a_toc_break_at_their_repeated_heading_level():
    doc = Document()
    doc.add_heading('The Book', 1)
    for n in (1, 2):
        doc.add_heading(f'Section {n}', 2)
        doc.add_paragraph('text')
    html, entries, _ = M._doc_to_html(doc)
    assert html.count('<mbp:pagebreak/>') == 1
    assert [e['label'] for e in entries] == ['The Book', 'Section 1', 'Section 2']


def test_language_tags_normalise_for_the_kindle():
    assert [M._language(t) for t in ('eng', 'it_IT', 'fra', '', 'pt-BR')] == ['en', 'it-IT', 'fr', 'en', 'pt-BR']
    assert M._locale('ita') == 0x10


def test_space_and_character_pack_into_one_byte():
    data = b'a b c d e f g h i j k l m n'
    packed = palmdoc_compress(data)
    assert len(packed) < len(data) and palmdoc_decompress(packed) == data
    assert bytes([ord('b') ^ 0x80]) in packed


def test_heading_levels_beyond_six_render_as_h6():
    from convertext.converters.ebooks.htmlbuild import block_to_html
    assert block_to_html({'type': 'heading', 'data': 'Deep', 'level': 9}) == '<h6>Deep</h6>'


def test_progressive_jpeg_is_re_encoded_as_baseline():
    from PIL import Image
    buf = BytesIO()
    Image.new('RGB', (40, 30), (200, 10, 10)).save(buf, 'JPEG', progressive=True)
    out = _to_jpeg(buf.getvalue(), (100, 100), 80)
    assert out != buf.getvalue() and not Image.open(BytesIO(out)).info.get('progressive')


def test_plain_text_unwraps_lines_and_handles_bom_and_legacy_encodings(tmp_path):
    from convertext.converters.readers import read_txt
    wrapped = tmp_path / 'wrapped.txt'
    wrapped.write_bytes(b'\xef\xbb\xbfTitle\r\n=====\r\n\r\nA line\r\nwrapped here.\r\n  \r\nNext one.\r\n')
    doc = read_txt(wrapped)
    assert doc.metadata['title'] == 'Title'
    assert [b['data'] for b in doc.content] == ['A line wrapped here.', 'Next one.']
    legacy = tmp_path / 'legacy.txt'
    legacy.write_bytes('Caff\u00e8 \u2013 citt\u00e0'.encode('cp1252'))
    import warnings
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter('always')
        assert read_txt(legacy).content[0]['data'] == 'Caff\u00e8 \u2013 citt\u00e0'
    assert any('Windows-1252' in str(w.message) for w in caught)


def test_markdown_carries_images_and_its_title(tmp_path):
    from convertext.converters.readers import read_markdown
    (tmp_path / 'fig.jpg').write_bytes(_jpeg())
    page = tmp_path / 'notes.md'
    page.write_text('# Field Notes\n\n![a figure](fig.jpg)\n\nText.\n')
    doc = read_markdown(page)
    assert doc.metadata['title'] == 'Field Notes'
    assert [b['type'] for b in doc.content] == ['heading', 'image', 'paragraph']


def test_docx_keeps_body_order_lists_links_and_page_breaks(tmp_path):
    import docx
    from docx.enum.text import WD_BREAK
    from docx.oxml import OxmlElement
    from docx.oxml.ns import qn
    from convertext.converters.documents.docx import DocxConverter
    source = docx.Document()
    source.add_heading('One', 1)
    para = source.add_paragraph('See ')
    rel = source.part.relate_to('https://example.org', 'http://schemas.openxmlformats.org/officeDocument/'
                                '2006/relationships/hyperlink', is_external=True)
    link, run, text = OxmlElement('w:hyperlink'), OxmlElement('w:r'), OxmlElement('w:t')
    link.set(qn('r:id'), rel)
    text.text = 'the site'
    run.append(text)
    link.append(run)
    para._p.append(link)
    source.add_paragraph('first', style='List Bullet')
    source.add_paragraph('second', style='List Bullet')
    table = source.add_table(rows=2, cols=2)
    table.cell(0, 0).text, table.cell(0, 1).text = 'H1', 'H2'
    table.cell(1, 0).text, table.cell(1, 1).text = 'a', 'b'
    source.add_paragraph().add_run().add_break(WD_BREAK.PAGE)
    source.add_heading('Two', 1)
    path = tmp_path / 'book.docx'
    source.save(path)

    doc = DocxConverter()._read_docx(path, {})
    assert [b['type'] for b in doc.content] == ['heading', 'paragraph', 'list', 'table', 'heading']
    assert doc.content[1]['data'] == 'See the site'
    assert doc.content[1]['runs'][-1]['href'] == 'https://example.org'
    assert doc.content[2]['items'] == ['first', 'second'] and doc.content[2]['ordered'] is False
    assert doc.content[4].get('page_break') is True


def test_mobi_reader_refuses_huff_compression_instead_of_returning_garbage(tmp_path):
    import pytest
    doc = Document()
    doc.add_paragraph('text')
    out = _write(doc, str(tmp_path))
    data = bytearray(out.read_bytes())
    rec0 = struct.unpack('>I', data[78:82])[0]
    data[rec0:rec0 + 2] = struct.pack('>H', 17480)
    out.write_bytes(bytes(data))
    with pytest.raises(ValueError, match='HUFF/CDIC'):
        Azw3Converter()._read_azw3(out, {})


def test_output_directory_is_created_when_missing(tmp_path):
    from convertext.config import Config
    from convertext.converters.loader import load_converters
    from convertext.core import ConversionEngine
    load_converters()
    out = tmp_path / 'new' / 'books'
    result = ConversionEngine(Config(), overrides={'output': {'directory': str(out)}}).convert(EPUB, 'mobi')
    assert result.success, result.error
    assert (out / 'test.mobi').read_bytes()[60:68] == b'BOOKMOBI'
