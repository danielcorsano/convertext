"""MOBI v6 write-only converter."""

import random
import re
import struct
import time
from collections import Counter, defaultdict
from html import escape as _html_escape
from pathlib import Path
from typing import Any, Dict, List, Optional

from convertext.converters.base import BaseConverter, Document
from convertext.converters.readers import read_source
from convertext.converters.ebooks.palmdoc import (
    palmdoc_compress as _palmdoc_compress, FLIS as _FLIS, EOF as _EOF,
)
from convertext.converters.ebooks.htmlbuild import block_to_html
from convertext.converters.ebooks.azw3 import (
    _prepare_image_records, _build_tagx, _encint, _align4,
)

_PALM_EPOCH = 2082844800  # seconds from 1904-01-01 to Unix epoch (1970-01-01)
_RECORD_SIZE = 4096       # a Kindle locates byte n in text record n // 4096, so every
                          # record but the last decompresses to exactly this many bytes

# Windows primary language IDs, the locale field a Kindle reads alongside EXTH 524.
_LOCALES = {
    'ar': 0x01, 'bg': 0x02, 'ca': 0x03, 'zh': 0x04, 'cs': 0x05, 'da': 0x06, 'de': 0x07,
    'el': 0x08, 'en': 0x09, 'es': 0x0A, 'fi': 0x0B, 'fr': 0x0C, 'he': 0x0D, 'hu': 0x0E,
    'is': 0x0F, 'it': 0x10, 'ja': 0x11, 'ko': 0x12, 'nl': 0x13, 'no': 0x14, 'nb': 0x14,
    'nn': 0x14, 'pl': 0x15, 'pt': 0x16, 'ro': 0x18, 'ru': 0x19, 'hr': 0x1A, 'sk': 0x1B,
    'sq': 0x1C, 'sv': 0x1D, 'th': 0x1E, 'tr': 0x1F, 'ur': 0x20, 'id': 0x21, 'uk': 0x22,
    'be': 0x23, 'sl': 0x24, 'et': 0x25, 'lv': 0x26, 'lt': 0x27, 'fa': 0x29, 'vi': 0x2A,
    'hy': 0x2B, 'eu': 0x2D, 'mk': 0x2F, 'af': 0x36, 'ka': 0x37, 'hi': 0x39, 'ga': 0x3C,
    'ms': 0x3E, 'kk': 0x3F, 'sw': 0x41, 'bn': 0x45, 'ta': 0x49, 'cy': 0x52, 'gl': 0x56,
}


# ISO 639-2 codes some EPUB tools write instead of the two-letter form a Kindle expects.
_ISO639_2 = {
    'ara': 'ar', 'cat': 'ca', 'chi': 'zh', 'zho': 'zh', 'cze': 'cs', 'ces': 'cs', 'dan': 'da',
    'dut': 'nl', 'nld': 'nl', 'eng': 'en', 'fin': 'fi', 'fre': 'fr', 'fra': 'fr', 'ger': 'de',
    'deu': 'de', 'gre': 'el', 'ell': 'el', 'heb': 'he', 'hin': 'hi', 'hun': 'hu', 'ita': 'it',
    'jpn': 'ja', 'kor': 'ko', 'nor': 'no', 'nob': 'nb', 'pol': 'pl', 'por': 'pt', 'rum': 'ro',
    'ron': 'ro', 'rus': 'ru', 'spa': 'es', 'swe': 'sv', 'tur': 'tr', 'ukr': 'uk',
}
# Heading of a generated contents page, in the book's language.
_TOC_TITLES = {
    'en': 'Table of Contents', 'it': 'Indice', 'fr': 'Table des matières', 'de': 'Inhalt',
    'es': 'Índice', 'pt': 'Índice', 'nl': 'Inhoud', 'sv': 'Innehåll', 'da': 'Indhold',
    'no': 'Innhold', 'nb': 'Innhold', 'fi': 'Sisällys', 'pl': 'Spis treści', 'ru': 'Содержание',
    'ja': '目次', 'zh': '目录',
}
_CONTENTS_LABELS = {t.casefold() for t in _TOC_TITLES.values()} | {
    'contents', 'sommario', 'inhaltsverzeichnis', 'table des matieres', 'indice general'}
_INVALID = re.compile('[\x00-\x08\x0b-\x1f\x7f-\x9f\ud800-\udfff]')


def _language(tag: str) -> str:
    """Canonical language tag ('eng' -> 'en', 'en_GB' -> 'en-GB'); 'en' when absent."""
    parts = _clean(tag or '').strip().replace('_', '-').split('-')
    primary = parts[0].lower()
    if not primary:
        return 'en'
    return '-'.join([_ISO639_2.get(primary, primary)] + parts[1:])


def _locale(language: str) -> int:
    """Map a language tag ('it', 'en-GB') to its Windows primary language ID; 0 if unknown."""
    return _LOCALES.get(_language(language).split('-')[0], 0)


def _clean(s: str) -> str:
    """Drop control characters and lone surrogates: neither is text a Kindle can show."""
    return _INVALID.sub('', s)


def _text_escape(s: str) -> str:
    """Escape text content: quotes stay literal, as in Calibre's MOBI output."""
    return _html_escape(_clean(s), quote=False)


def _build_fcis(text_length: int) -> bytes:
    """Build FCIS record."""
    return (b'FCIS\x00\x00\x00\x14\x00\x00\x00\x10'
            b'\x00\x00\x00\x01\x00\x00\x00\x00'
            + struct.pack('>I', text_length)
            + b'\x00\x00\x00\x00\x00\x00\x00\x20'
            b'\x00\x00\x00\x08\x00\x01\x00\x01\x00\x00\x00\x00')

class ToMobiConverter(BaseConverter):
    """Convert documents to MOBI v6 format for Kindle."""

    @property
    def input_formats(self) -> List[str]:
        return ['txt', 'html', 'htm', 'md', 'epub', 'docx', 'pdf']

    @property
    def output_formats(self) -> List[str]:
        return ['mobi']

    def convert(self, source_path: Path, target_path: Path, config: Dict[str, Any]) -> bool:
        doc = read_source(source_path, config)
        self._apply_metadata_overrides(doc, source_path, config)
        return _write_mobi(doc, target_path)

# ── MOBI v6 rawml ─────────────────────────────────────────────────────────────

_PLACEHOLDER = 'filepos=0000000000'
# Only a placeholder inside a tag is patched: escaped text never holds a raw '>'.
_PLACEHOLDER_IN_TAG = re.compile(re.escape(_PLACEHOLDER) + r'(?= ?/?>)')
_EXTERNAL = re.compile(r'(https?|mailto):', re.I)
_GENERATED_TOC = '\x00generated-toc'
_PAGEBREAK = '<mbp:pagebreak/>'

def _toc_page_key(doc: Document, available: set, toc: list):
    """Key of the book's own contents page, or a marker to generate one."""
    if doc.landmarks.get('toc') in available:
        return doc.landmarks['toc']
    if not toc:
        return None
    for entry, target in toc:
        if ' '.join((entry.get('label') or '').split()).casefold() in _CONTENTS_LABELS:
            return target
    return _GENERATED_TOC

def _entry_key(entry: dict) -> str:
    return f"{entry['src']}#{entry['fragment']}" if entry.get('fragment') else entry['src']

def _usable_toc(doc: Document, available: set) -> list:
    """(entry, anchor key) for each TOC entry that reaches the text; [] if the TOC is degenerate.

    An entry whose fragment names no element falls back to the start of its
    document, as a reading system does. A TOC reaching at most one place while
    the book has chapter headings is treated as absent, so the headings navigate.
    """
    resolved = []
    for entry in doc.toc:
        key = _entry_key(entry)
        target = key if key in available else (entry['src'] if entry['src'] in available else None)
        if target:
            resolved.append((entry, target))
    if len({target for _, target in resolved}) < 2:
        level = _chapter_level(doc.content)
        if sum(1 for b in doc.content
               if b.get('type') == 'heading' and int(b.get('level') or 1) <= level) >= 2:
            return []
    return resolved

def _starts_document(block: dict) -> bool:
    """True for the first block of a source document (it carries the bare file key)."""
    return any('#' not in key for key in block.get('anchors', ()))

def _same_title(text: str, label: str) -> bool:
    """True when one names the other: equal, or a prefix ending at a word boundary."""
    a, b = (' '.join(s.split()).casefold() for s in (text, label))
    if not a or not b:
        return False
    short, long = sorted((a, b), key=len)
    return long.startswith(short) and (len(long) == len(short) or not long[len(short)].isalnum())

def _chapter_level(blocks: list) -> int:
    """Heading level that divides a book without a TOC: the highest used more than once."""
    counts = Counter(min(max(int(b.get('level') or 1), 1), 6) for b in blocks if b.get('type') == 'heading')
    repeated = [level for level, count in counts.items() if count > 1]
    return min(repeated or counts or [1])

def _page_plan(doc: Document, sections: dict) -> tuple:
    """Decide where pages start and which anchors move onto a section's heading.

    A page starts at every source document (each EPUB spine item opens a page in
    any reader), at a CSS page break, and at each top-level TOC target. Headings
    directly above a TOC target belong to its section, so the page starts at the
    first of them and the target's anchor moves there: a jump then shows the
    chapter title instead of skipping past it. Without a TOC, chapter-level
    headings start pages. Returns ({block index: TOC label or None}, {anchor key:
    block index}).
    """
    blocks = doc.content
    chapter_level = _chapter_level(blocks)
    starts: Dict[int, Optional[str]] = {}
    relocated: Dict[str, int] = {}
    for i, block in enumerate(blocks):
        keys = [k for k in block.get('anchors', ()) if k in sections]
        label = sections[keys[0]] if keys else None
        if label is not None and not _starts_document(block):
            j = i
            while (j > 0 and j - 1 not in starts and blocks[j - 1].get('type') == 'heading'):
                j -= 1
                if _starts_document(blocks[j]):
                    break
            for key in keys:
                if j != i:
                    relocated[key] = j
            starts[j] = label
        elif label is not None or _starts_document(block) or block.get('page_break'):
            starts[i] = label if label is not None else starts.get(i)
        elif (not sections and block.get('type') == 'heading'
              and int(block.get('level') or 1) <= chapter_level):
            starts[i] = None
    return starts, relocated

def _doc_to_html(doc: Document, img_ref=None) -> tuple:
    """Convert Document to MOBI-compatible HTML.

    Returns (html_str, toc_entries, text_start) where text_start is the rawml
    offset the Kindle opens the book at.

    Internal links resolve in a second pass: every ``filepos`` is written as a
    fixed-width placeholder first, so the byte offsets measured while building
    stay valid when the placeholders are patched with real targets.
    """
    link_targets: List[str] = []
    anchor_offsets: Dict[str, int] = {}
    pending_anchors: List[str] = []

    # Only link to targets that exist; anything else renders as plain text
    # rather than a tappable link that goes nowhere on the device.
    available = {a for block in doc.content for a in block.get('anchors', ())}

    def link_ref(href):
        """Register a reachable link target and return its placeholder; web links pass through."""
        if href and _EXTERNAL.match(href):
            return f'href="{_html_escape(_clean(href), quote=True)}"'
        if href not in available:
            return None
        link_targets.append(href)
        return _PLACEHOLDER

    toc = _usable_toc(doc, available)
    toc_key = _toc_page_key(doc, available, toc)
    if toc_key == _GENERATED_TOC:
        available.add(_GENERATED_TOC)
    start_key = doc.landmarks.get('text') if doc.landmarks.get('text') in available else None
    references = []
    if toc_key:
        link_targets.append(toc_key)
        references.append(f'<reference type="toc" title="Table of Contents" {_PLACEHOLDER} />')
    if start_key:
        link_targets.append(start_key)
        references.append(f'<reference type="text" title="Beginning" {_PLACEHOLDER} />')
    head = '<html><head>'
    if references:
        head += f'<guide>{"".join(references)}</guide>'
    head += '</head><body>'

    parts = [head]
    running = len(head.encode('utf-8'))  # bytes of '\n'.join(parts) so far
    headings = []

    def emit_raw(frag):
        """Append a fragment without claiming the queued anchors."""
        nonlocal running
        parts.append(frag)
        running += 1 + len(frag.encode('utf-8'))

    def emit(frag):
        """Append a fragment, resolving any anchors queued for it."""
        offset = running + 1  # +1 for the \n that '\n'.join inserts
        for key in pending_anchors:
            anchor_offsets.setdefault(key, offset)
        pending_anchors.clear()
        emit_raw(frag)
        return offset

    # Sections come from the source's own top-level TOC; chapter headings are the
    # fallback for sources that carry no usable navigation (txt, md, docx, html).
    sections = {target: (e.get('label') or '') for e, target in reversed(toc) if e.get('level', 0) == 0}
    starts, relocated = _page_plan(doc, sections)
    chapter_level = _chapter_level(doc.content)
    moved_to = defaultdict(list)
    for key, index in relocated.items():
        moved_to[index].append(key)

    page_has_content = page_has_body = False
    for i, block in enumerate(doc.content):
        pending_anchors.extend(moved_to.get(i, ()))
        pending_anchors.extend(k for k in block.get('anchors', ()) if k not in relocated)
        frag = block_to_html(block, escape=_text_escape, img_ref=img_ref, link_ref=link_ref, legacy=True)

        if i in starts:
            # A source file or CSS break always opens a page; a section heading
            # waits for body text, so a title and its first section stay together.
            forced = _starts_document(block) or block.get('page_break')
            if page_has_content if forced else page_has_body:
                emit_raw(_PAGEBREAK)
                page_has_content = page_has_body = False
            label = starts[i]
            # A chapter titled by an image or its own heading needs no synthetic one.
            if (label and block.get('type') not in ('heading', 'image')
                    and not _same_title(block.get('data', ''), label)):
                emit(f'<h1>{_text_escape(label)}</h1>')
                page_has_content = True
        if not frag:
            continue
        offset = emit(frag)
        page_has_content = True
        page_has_body = page_has_body or block.get('type') != 'heading'
        if (not sections and block.get('type') == 'heading'
                and int(block.get('level') or 1) <= chapter_level):
            headings.append({'label': ' '.join(_clean(block.get('data', '')).split()), 'offset': offset})

    if toc_key == _GENERATED_TOC:
        if page_has_content:
            emit_raw(_PAGEBREAK)
        pending_anchors.append(_GENERATED_TOC)
        title = _TOC_TITLES.get(_language(doc.metadata.get('language', '')).split('-')[0], _TOC_TITLES['en'])
        emit(f'<h1>{_text_escape(title)}</h1>')
        for entry, target in toc:
            attr = link_ref(target)
            label = _text_escape(entry.get('label') or '')
            emit(f'<p><a {attr}>{label}</a></p>' if attr else f'<p>{label}</p>')

    tail = '</body></html>'
    parts.append(tail)
    running += 1 + len(tail.encode('utf-8'))
    html_str = '\n'.join(parts)

    if link_targets:
        pos = iter(link_targets)
        html_str = _PLACEHOLDER_IN_TAG.sub(
            lambda _m: f'filepos={anchor_offsets.get(next(pos), 0):010d}', html_str)

    first_fragment = len(head.encode('utf-8')) + 1  # past the head
    text_start = anchor_offsets.get(start_key, first_fragment) if start_key else first_fragment
    return html_str, _toc_entries(toc, anchor_offsets, headings, running), text_start

def _toc_entries(toc: list, anchor_offsets: dict, headings: list, html_len: int) -> list:
    """Resolve the usable TOC to rawml offsets, falling back to chapter headings.

    The result is flat, sorted and gap-free: each entry runs to the next one and
    the last to the end of the text, which is what the NCX index and the
    trailing byte sequences describe.
    """
    entries = []
    seen = set()
    for entry, target in toc:
        offset = anchor_offsets.get(target)
        if offset is None or offset in seen:
            continue
        seen.add(offset)
        label = ' '.join(_clean(entry.get('label') or '').split()) or 'Chapter'
        entries.append({'label': label, 'offset': offset})
    entries.sort(key=lambda e: e['offset'])

    if not entries:
        entries = headings
    for i, entry in enumerate(entries):
        next_offset = entries[i + 1]['offset'] if i + 1 < len(entries) else html_len
        entry['length'] = next_offset - entry['offset']
    return entries

# ── Text records and their trailing entries ───────────────────────────────────

def _backward_varint(value: int) -> bytes:
    """Encode value so it reads from its last byte backwards (high bit on the first)."""
    groups = bytearray()
    while True:
        groups.append(value & 0x7F)
        value >>= 7
        if not value:
            break
    groups.reverse()
    groups[0] |= 0x80
    return bytes(groups)

def _trailing_entry(payload: bytes) -> bytes:
    """Append the entry's total size, itself included, as a backward varint."""
    size = len(payload) + 1
    while len(payload) + len(_backward_varint(size)) != size:
        size += 1
    return payload + _backward_varint(size)

def _overlap(text: bytes, end: int) -> bytes:
    """Bytes past ``end`` that complete a UTF-8 character the record boundary splits."""
    if end >= len(text):
        return b''
    lead = end - 1
    while lead > end - 4 and (text[lead] & 0xC0) == 0x80:
        lead -= 1
    first = text[lead]
    width = 4 if first >= 0xF0 else 3 if first >= 0xE0 else 2 if first >= 0xC0 else 1
    return text[end:lead + width] if lead + width > end else b''

def _record_tbs(entries: list, start: int) -> bytes:
    """Trailing byte sequence naming the NCX entries present in one text record.

    One entry spanning the whole record, one entry only starting or only ending
    in it, or else the first entry present plus a count of entries present.
    """
    end = start + _RECORD_SIZE
    starts: List[int] = []
    completes: List[int] = []
    ends: List[int] = []
    spans: Optional[int] = None
    for index, entry in enumerate(entries):
        first, stop = entry['offset'], entry['offset'] + entry['length']
        if first >= end:
            break
        if stop <= start:
            continue
        if first >= start:
            (completes if stop <= end else starts).append(index)
        elif stop <= end:
            ends.append(index)
        else:
            spans = index
    if spans is not None:
        return _encint(spans << 3 | 0b011) + _encint(0) + _encint(0)
    present = sorted(starts + completes + ends)
    if not present:
        return b''
    if not completes and len(present) == 1:
        return _encint(present[0] << 3 | 0b010) + _encint(0)
    return _encint(present[0] << 3 | 0b110) + _encint(0) + bytes([min(len(present), 0xFF)])

def _text_records(text: bytes, toc_entries: list) -> tuple:
    """Split rawml into compressed 4096-byte records with their trailing entries.

    Each record carries the bytes that finish a character split by its end
    (flag 0x1) and, when the book has an NCX index, the sequence naming the
    index entries inside it (flag 0x2). Returns (records, extra_data_flags).
    """
    flags = 0b11 if toc_entries else 0b01
    records = []
    for start in range(0, max(len(text), 1), _RECORD_SIZE):
        overlap = _overlap(text, start + _RECORD_SIZE)
        record = _palmdoc_compress(text[start:start + _RECORD_SIZE]) + overlap + bytes([len(overlap)])
        if toc_entries:
            record += _trailing_entry(_record_tbs(toc_entries, start))
        records.append(record)
    return records, flags

# ── NCX index ─────────────────────────────────────────────────────────────────

_INDX_LIMIT = 0xFFF0  # IDXT offsets and CNCX positions are 16-bit, so no record may pass 64 KB
_NCX_TAGX = [(1, 1, 1, 0), (2, 1, 2, 0), (3, 1, 4, 0), (4, 1, 8, 0), (0, 0, 0, 1)]

def _hex_ident(number: int) -> bytes:
    """Entry identifier: uppercase hex padded to an even length ('00', '29', '0100')."""
    digits = f'{number:X}'
    return digits.zfill(len(digits) + len(digits) % 2).encode('ascii')

def _indx_header(tagx: bytes, geometry: list, total: int, num_cncx: int) -> bytes:
    """INDX header record: TAGX, then the last identifier and entry count of each data record."""
    header = bytearray(192)
    header[0:4] = b'INDX'
    struct.pack_into('>I', header, 4, 192)
    struct.pack_into('>I', header, 16, 2)
    struct.pack_into('>I', header, 24, len(geometry))
    struct.pack_into('>I', header, 28, 65001)
    struct.pack_into('>I', header, 32, 0xFFFFFFFF)
    struct.pack_into('>I', header, 36, total)
    struct.pack_into('>I', header, 52, num_cncx)
    struct.pack_into('>I', header, 180, 192)
    body = _align4(tagx)
    geo = bytearray()
    offsets = []
    for ident, count in geometry:
        offsets.append(192 + len(body) + len(geo))
        geo += bytes([len(ident)]) + ident + struct.pack('>H', count)
    geo_aligned = _align4(bytes(geo))
    idxt = _align4(b'IDXT' + b''.join(struct.pack('>H', o) for o in offsets))
    struct.pack_into('>I', header, 20, 192 + len(body) + len(geo_aligned))
    return bytes(header) + body + geo_aligned + idxt

def _indx_data(entries: list) -> bytes:
    """INDX data record: the entries, then IDXT with each entry's offset."""
    header = bytearray(192)
    header[0:4] = b'INDX'
    struct.pack_into('>I', header, 4, 192)
    struct.pack_into('>I', header, 12, 1)
    offsets, pos = [], 192
    for entry in entries:
        offsets.append(pos)
        pos += len(entry)
    body = _align4(b''.join(entries))
    idxt = _align4(b'IDXT' + b''.join(struct.pack('>H', o) for o in offsets))
    struct.pack_into('>I', header, 20, 192 + len(body))
    struct.pack_into('>I', header, 24, len(entries))
    header[28:36] = b'\xFF' * 8
    return bytes(header) + body + idxt

def _build_ncx_index(toc_entries: list) -> list:
    """NCX index records: header, data record(s), CNCX label record(s); [] without a TOC.

    Labels are packed into CNCX records of at most 64 KB, an entry naming its
    label as record << 16 | position. Entries split across data records the same
    way, so a book with thousands of TOC entries still produces a valid index.
    """
    if not toc_entries:
        return []

    cncx, label_offsets, buf = [], [], bytearray()
    for entry in toc_entries:
        label = entry['label'].encode('utf-8')[:500].decode('utf-8', 'ignore').encode('utf-8')
        item = _encint(len(label)) + label
        if len(buf) + len(item) > _INDX_LIMIT:
            cncx.append(_align4(bytes(buf)))
            buf = bytearray()
        label_offsets.append(len(cncx) << 16 | len(buf))
        buf += item
    cncx.append(_align4(bytes(buf)))

    groups: List[list] = [[]]
    size = 0
    for number, entry in enumerate(toc_entries):
        ident = _hex_ident(number)
        body = (bytes([len(ident)]) + ident + b'\x0F'
                + _encint(entry['offset']) + _encint(entry['length'])
                + _encint(label_offsets[number]) + _encint(0))
        if groups[-1] and 192 + size + len(body) + 8 + 2 * (len(groups[-1]) + 1) > _INDX_LIMIT:
            groups.append([])
            size = 0
        groups[-1].append((ident, body))
        size += len(body)

    geometry = [(group[-1][0], len(group)) for group in groups]
    header = _indx_header(_build_tagx(_NCX_TAGX), geometry, len(toc_entries), len(cncx))
    return [header] + [_indx_data([body for _, body in group]) for group in groups] + cncx

# ── Record 0 and the PalmDB container ─────────────────────────────────────────

def _build_exth(title: str, author: str, language: str = 'en',
                metadata: Optional[dict] = None, cover_offset: int = -1,
                thumb_offset: int = -1, text_start: int = -1) -> bytes:
    """Build EXTH header block with metadata records."""
    metadata = metadata or {}

    def rec(code, payload):
        return struct.pack('>II', code, 8 + len(payload)) + payload

    def text(value, limit=None):
        data = ' '.join(_clean(str(value)).split()).encode('utf-8')
        return data[:limit].decode('utf-8', 'ignore').encode('utf-8') if limit else data

    records = [rec(100, text(author))] if text(author) else []
    records += [rec(503, text(title)), rec(524, _language(language).encode('ascii', 'ignore'))]
    for code, key in [(101, 'publisher'), (103, 'description'), (105, 'subject')]:
        if metadata.get(key) and text(metadata[key]):
            records.append(rec(code, text(metadata[key], 500)))
    if metadata.get('date') and text(metadata['date']):
        records.append(rec(106, text(metadata['date'])))
    if cover_offset >= 0:
        records.append(rec(201, struct.pack('>I', cover_offset)))
    if thumb_offset >= 0:
        records.append(rec(202, struct.pack('>I', thumb_offset)))
    if text_start >= 0:
        records.append(rec(116, struct.pack('>I', text_start)))  # where reading opens

    data = b''.join(records)
    raw_len = 12 + len(data)
    padding = (4 - (raw_len % 4)) % 4
    return (b'EXTH'
            + struct.pack('>II', raw_len + padding, len(records))
            + data
            + b'\x00' * padding)

def _mobi_record_layout(num_text, num_images, num_index):
    """Compute record indices: text, NCX index, images, FLIS, FCIS, EOF (Calibre's order)."""
    i = num_text + 1
    ncx_idx = i if num_index else -1
    i += num_index
    first_image = i if num_images else -1
    i += num_images
    flis_idx = i; i += 1
    fcis_idx = i; i += 1
    total = i + 1  # +1 for EOF
    return {
        'first_image': first_image, 'ncx_idx': ncx_idx,
        'flis_idx': flis_idx, 'fcis_idx': fcis_idx, 'total': total,
    }

def _build_record0(doc: Document, text_length: int, num_text_records: int,
                    flis_idx: int, fcis_idx: int, exth: bytes,
                    first_image: int = -1, ncx_idx: int = -1, num_images: int = 0,
                    extra_flags: int = 0, unique_id: int = 0) -> bytes:
    """Build PalmDB record 0: PalmDOC header + MOBI v6 header (232B) + EXTH + title."""
    title = ' '.join(_clean(str(doc.metadata.get('title') or 'Unknown')).split()) or 'Unknown'
    title_bytes = title.encode('utf-8')
    full_name_offset = 16 + 232 + len(exth)

    # PalmDOC header — 16 bytes
    palmdoc = struct.pack('>HHIHHI',
        2,                   # compression = PalmDOC
        0,                   # reserved
        text_length,         # uncompressed text length
        num_text_records,    # number of text records
        _RECORD_SIZE,        # max record size
        0,                   # current position
    )
    assert len(palmdoc) == 16

    # MOBI v6 header — 232 bytes (offsets from MOBI magic 'MOBI')
    FF = 0xFFFFFFFF
    first_non_book = num_text_records + 1
    last_content = first_image + num_images - 1 if num_images else num_text_records

    mobi = b'MOBI'
    mobi += struct.pack('>I', 232)                           # +4: header_length
    mobi += struct.pack('>I', 2)                             # +8: mobi_type = book
    mobi += struct.pack('>I', 65001)                         # +12: text_encoding = UTF-8
    mobi += struct.pack('>I', unique_id)                     # +16
    mobi += struct.pack('>I', 6)                             # +20: file_version
    mobi += b'\xff' * 40                                     # +24-63: unused indices
    mobi += struct.pack('>I', first_non_book)                # +64
    mobi += struct.pack('>I', full_name_offset)              # +68: from record 0 start
    mobi += struct.pack('>I', len(title_bytes))              # +72
    mobi += struct.pack('>I', _locale(doc.metadata.get('language', 'en')))  # +76: locale
    mobi += struct.pack('>II', 0, 0)                         # +80: input/output language
    mobi += struct.pack('>I', 6)                             # +88: min_version
    mobi += struct.pack('>I', first_image if first_image >= 0 else FF)  # +92: first_image_index
    mobi += struct.pack('>IIII', 0, 0, 0, 0)                # +96-111: huffman fields
    mobi += struct.pack('>I', 0x50)                          # +112: exth_flags (has EXTH)
    mobi += b'\x00' * 32                                     # +116-147: unknown
    mobi += struct.pack('>I', FF)                            # +148: unknown
    mobi += struct.pack('>I', FF)                            # +152: drm_offset (none)
    mobi += struct.pack('>I', 0)                             # +156: drm_count
    mobi += struct.pack('>I', 0)                             # +160: drm_size
    mobi += struct.pack('>I', 0)                             # +164: drm_flags
    mobi += b'\x00' * 8                                      # +168-175: unknown
    mobi += struct.pack('>HH', 1, last_content)              # +176: first/last content record
    mobi += struct.pack('>I', 1)                             # +180: unknown, always 1
    mobi += struct.pack('>I', fcis_idx)                      # +184: FCIS record
    mobi += struct.pack('>I', 1)                             # +188: FCIS count
    mobi += struct.pack('>I', flis_idx)                      # +192: FLIS record
    mobi += struct.pack('>I', 1)                             # +196: FLIS count
    mobi += b'\x00' * 8                                      # +200-207: unknown
    mobi += struct.pack('>II', FF, 0)                        # +208: srcs_record/count (none)
    mobi += struct.pack('>II', FF, FF)                       # +216-223: unknown
    mobi += struct.pack('>I', extra_flags)                   # +224: extra_data_flags
    mobi += struct.pack('>I', ncx_idx if ncx_idx >= 0 else FF)  # +228: INDX record
    assert len(mobi) == 232

    record0 = palmdoc + mobi + exth + title_bytes
    pad = (4 - (len(record0) % 4)) % 4
    return record0 + b'\x00' * pad

def _write_palmdb(path: Path, all_records: List[bytes], title: str) -> bool:
    """Write PalmDB container with all records."""
    n = len(all_records)

    # palmdb_header(78) + record_list(8*n) + gap(2) + record data
    data_start = 78 + 8 * n + 2
    offsets = []
    pos = data_start
    for rec in all_records:
        offsets.append(pos)
        pos += len(rec)

    now = (int(time.time()) + _PALM_EPOCH) & 0xFFFFFFFF
    name = ''.join(c if 32 <= ord(c) < 128 else '_' for c in title).replace(' ', '_')
    palm_name = name[:31].encode('ascii').ljust(32, b'\x00')

    header = palm_name                                        # 32
    header += struct.pack('>HH', 0, 0)                       # attributes, version → 36
    header += struct.pack('>III', now, now, 0)               # creation, modification, backup → 48
    header += struct.pack('>III', 0, 0, 0)                   # mod_num, app_info, sort_info → 60
    header += b'BOOKMOBI'                                     # type + creator → 68
    header += struct.pack('>II', 2 * n - 1, 0)               # unique_id_seed, next_list_id → 76
    header += struct.pack('>H', n)                            # num_records → 78
    assert len(header) == 78

    with open(path, 'wb') as f:
        f.write(header)
        for i, offset in enumerate(offsets):
            f.write(struct.pack('>I', offset))               # record data offset
            f.write(struct.pack('>I', 2 * i))                # attributes (0) + unique ID
        f.write(b'\x00\x00')                                 # gap
        for rec in all_records:
            f.write(rec)

    return True

def _write_mobi(doc: Document, path: Path) -> bool:
    """Orchestrate MOBI v6 file creation from a Document."""
    doc.metadata['title'] = doc.metadata.get('title') or path.stem

    image_records, cover_off, thumb_off, recindex = _prepare_image_records(doc, inline=True)
    num_images = len(image_records)

    def img_tag(name):
        """MOBI6 references an image by its 1-based index among the image records."""
        index = recindex.get(name)
        return f'<img recindex="{index:05d}"></img>' if index else None

    html_str, toc_entries, text_start = _doc_to_html(doc, img_ref=img_tag)
    html_bytes = html_str.encode('utf-8')

    text_records, extra_flags = _text_records(html_bytes, toc_entries)
    num_text = len(text_records)
    ncx_index = _build_ncx_index(toc_entries)
    layout = _mobi_record_layout(num_text, num_images, len(ncx_index))

    title = doc.metadata.get('title', 'Unknown')
    author = doc.metadata.get('author', '')
    language = doc.metadata.get('language', 'en')
    exth = _build_exth(title, author, language, metadata=doc.metadata,
                       cover_offset=cover_off, thumb_offset=thumb_off,
                       text_start=text_start)

    rec0 = _build_record0(doc, len(html_bytes), num_text,
                           layout['flis_idx'], layout['fcis_idx'], exth,
                           first_image=layout['first_image'],
                           ncx_idx=layout['ncx_idx'], num_images=num_images,
                           extra_flags=extra_flags,
                           unique_id=random.randint(1, 0xFFFFFFFF))

    all_records = [rec0]
    all_records.extend(text_records)
    all_records.extend(ncx_index)
    all_records.extend(image_records)
    all_records.extend([_FLIS, _build_fcis(len(html_bytes)), _EOF])

    assert len(all_records) == layout['total'], \
        f"Record count mismatch: {len(all_records)} != {layout['total']}"

    return _write_palmdb(path, all_records, title)
