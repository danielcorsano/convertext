"""EPUB format converter - native Python implementation."""

import datetime as dt
import warnings
import posixpath
from pathlib import Path
from typing import Any, Dict, List
from urllib.parse import unquote
import zipfile
from lxml import etree
from bs4 import BeautifulSoup

from convertext.converters.readers import collect_blocks, data_uri_image, image_format, read_source
from convertext.converters.ebooks.htmlbuild import block_to_html
from convertext.converters.utils import escape_html
from convertext.converters.base import BaseConverter, Document

class EpubConverter(BaseConverter):
    """Lightweight EPUB format converter (native Python)."""

    @property
    def input_formats(self) -> List[str]:
        return ['epub']

    @property
    def output_formats(self) -> List[str]:
        return ['txt', 'html', 'md']

    def convert(self, source_path: Path, target_path: Path, config: Dict[str, Any]) -> bool:
        """Convert EPUB to target format."""
        doc = self._read_epub(source_path, config)
        self._apply_metadata_overrides(doc, source_path, config)

        target_fmt = target_path.suffix.lstrip('.').lower()
        if target_fmt == 'txt':
            return self._write_txt(doc, target_path)
        elif target_fmt == 'html':
            return self._write_html(doc, target_path)
        elif target_fmt == 'md':
            return self._write_md(doc, target_path)

        return False

    def _read_epub(self, path: Path, config: Dict[str, Any]) -> Document:
        """Read EPUB - native parser using zipfile + lxml."""
        doc = Document()

        with zipfile.ZipFile(path, 'r') as zf:
            # Find OPF file location from container.xml
            container = etree.fromstring(zf.read('META-INF/container.xml'))
            opf_path = container.find('.//{urn:oasis:names:tc:opendocument:xmlns:container}rootfile').get('full-path')

            # Parse OPF for metadata and spine
            opf = etree.fromstring(zf.read(opf_path))
            base_dir = posixpath.dirname(opf_path)  # zip paths are POSIX on every OS

            ns = {'opf': 'http://www.idpf.org/2007/opf', 'dc': 'http://purl.org/dc/elements/1.1/'}
            doc.metadata.update(_read_metadata(opf, ns))

            # Get spine order (reading order)
            manifest = {item.get('id'): item.get('href')
                       for item in opf.findall('.//opf:manifest/opf:item', ns)}
            manifest_types = {item.get('id'): item.get('media-type', '')
                             for item in opf.findall('.//opf:manifest/opf:item', ns)}

            cover_id = _cover_id(opf, ns, manifest, manifest_types)
            if cover_id:
                cover_href = _zpath(base_dir, manifest[cover_id])
                try:
                    cover_data = zf.read(cover_href)
                    fmt = manifest_types.get(cover_id, '').split('/')[-1].replace('jpeg', 'jpg')
                    doc.images['cover'] = {'data': cover_data, 'format': fmt or 'jpg'}
                except KeyError:
                    warnings.warn(f"Cover image {cover_href} is missing from the EPUB", stacklevel=2)

            doc.toc = _read_toc(zf, opf, ns, manifest, base_dir)
            doc.landmarks = _read_landmarks(zf, opf, ns, base_dir)

            spine_items = opf.findall('.//opf:spine/opf:itemref', ns)
            load_stylesheet = _stylesheet_loader(zf)
            carry: List[str] = []

            # Read content in spine order
            for itemref in spine_items:
                idref = itemref.get('idref')
                if idref not in manifest or not _is_document(manifest_types.get(idref, ''),
                                                             manifest[idref]):
                    continue
                content_path = _zpath(base_dir, manifest[idref])
                try:
                    raw = zf.read(content_path)
                except KeyError:
                    warnings.warn(f"Spine item {content_path} is missing from the EPUB", stacklevel=2)
                    continue
                soup = BeautifulSoup(_decode(raw), 'html.parser')
                carry = collect_blocks(soup, doc, src=content_path,
                                       resolve_image=_image_resolver(zf, content_path),
                                       load_stylesheet=lambda href, p=content_path: load_stylesheet(p, href),
                                       carry=carry)

        return doc

    def _write_txt(self, doc: Document, path: Path) -> bool:
        """Write Document to plain text."""
        with open(path, 'w', encoding='utf-8') as f:
            if doc.metadata.get('title'):
                f.write(doc.metadata['title'] + '\n')
                f.write('=' * len(doc.metadata['title']) + '\n\n')
            if doc.metadata.get('author'):
                f.write(f"By: {doc.metadata['author']}\n\n")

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

        if doc.metadata.get('title'):
            html_parts.append(f"<h1>{escape_html(doc.metadata['title'])}</h1>")
        if doc.metadata.get('author'):
            html_parts.append(f"<p><em>By {escape_html(doc.metadata['author'])}</em></p>")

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
                    f.write('#' * (block['level'] + 1) + ' ' + block['data'] + '\n\n')
        return True

class ToEpubConverter(BaseConverter):
    """Convert various formats to EPUB."""

    @property
    def input_formats(self) -> List[str]:
        return ['txt', 'html', 'htm', 'md', 'docx']

    @property
    def output_formats(self) -> List[str]:
        return ['epub']

    def convert(self, source_path: Path, target_path: Path, config: Dict[str, Any]) -> bool:
        """Convert to EPUB."""
        try:
            doc = read_source(source_path, config)
        except ValueError:
            return False
        self._apply_metadata_overrides(doc, source_path, config)

        return self._create_epub(doc, target_path, config, target_path.stem)

    def _create_epub(self, doc: Document, path: Path, config: Dict[str, Any], default_title: str) -> bool:
        """Create EPUB from Document - native implementation."""
        import uuid

        title = doc.metadata.get('title', default_title)
        author = doc.metadata.get('author', 'Unknown')
        language = doc.metadata.get('language', 'en')
        uid = str(uuid.uuid4())

        images = _epub_image_files(doc)

        def img_tag(name):
            """EPUB references an image by its path relative to the XHTML."""
            entry = images.get(name)
            return f'<img src="{entry[0]}" alt=""/>' if entry else None

        # Split content into chapters
        chapters: List[List[str]] = []
        current_chapter: List[str] = []
        chapter_titles: List[str] = []

        for block in doc.content:
            if block['type'] == 'heading' and block.get('level', 1) == 1:
                if current_chapter:
                    chapters.append(current_chapter)
                    current_chapter = []
                chapter_titles.append(block['data'])
            frag = block_to_html(block, escape=escape_html, img_ref=img_tag)
            if frag:
                current_chapter.append(frag)

        if current_chapter:
            chapters.append(current_chapter)

        if not chapters:
            chapters = [['<p>No content</p>']]
            chapter_titles = ['Content']

        if not chapter_titles:
            chapter_titles = [f'Chapter {i+1}' for i in range(len(chapters))]

        # Create EPUB ZIP structure
        with zipfile.ZipFile(path, 'w', zipfile.ZIP_DEFLATED) as zf:
            # mimetype (must be uncompressed and first)
            zf.writestr('mimetype', 'application/epub+zip', compress_type=zipfile.ZIP_STORED)

            # container.xml
            container_xml = '''<?xml version="1.0" encoding="UTF-8"?>
<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">
  <rootfiles>
    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>
  </rootfiles>
</container>'''
            zf.writestr('META-INF/container.xml', container_xml)

            # Generate manifest and spine items
            manifest_items = []
            spine_items = []
            toc_items = []

            cover_id = None
            for index, (name, (href, media_type, is_cover)) in enumerate(images.items()):
                image_id = f'img{index}'
                properties = ''
                if is_cover:
                    cover_id = image_id
                    properties = ' properties="cover-image"'
                manifest_items.append(f'    <item id="{image_id}" href="{href}" '
                                      f'media-type="{media_type}"{properties}/>')
                # Raster images carry their own compression; deflating them again
                # costs time for nothing. SVG is text, so it still benefits.
                compression = (zipfile.ZIP_DEFLATED if media_type == 'image/svg+xml'
                               else zipfile.ZIP_STORED)
                zf.writestr(f'OEBPS/{href}', doc.images[name]['data'],
                            compress_type=compression)

            for i, (chapter, chapter_title) in enumerate(zip(chapters, chapter_titles), 1):
                filename = f'chap_{i:02d}.xhtml'
                manifest_items.append(f'    <item id="chapter{i}" href="{filename}" media-type="application/xhtml+xml"/>')
                spine_items.append(f'    <itemref idref="chapter{i}"/>')
                toc_items.append(f'    <navPoint id="navPoint-{i}" playOrder="{i}">\n      <navLabel><text>{escape_html(chapter_title)}</text></navLabel>\n      <content src="{filename}"/>\n    </navPoint>')

                # Write chapter XHTML
                xhtml = f'''<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE html>
<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops">
<head>
  <title>{escape_html(chapter_title)}</title>
</head>
<body>
{''.join(chapter)}
</body>
</html>'''
                zf.writestr(f'OEBPS/{filename}', xhtml)

            # Joined outside the f-strings: a backslash inside one is a syntax error before Python 3.12.
            manifest_xml, spine_xml, toc_xml = (''.join(item + '\n' for item in items)
                                                for items in (manifest_items, spine_items, toc_items))

            # content.opf
            opf = f'''<?xml version="1.0" encoding="UTF-8"?>
<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="uid">
  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">
    <dc:identifier id="uid">{uid}</dc:identifier>
    <dc:title>{escape_html(title)}</dc:title>
    <dc:creator>{escape_html(author)}</dc:creator>
    <dc:language>{language}</dc:language>
    <meta property="dcterms:modified">{dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}</meta>
{f'    <meta name="cover" content="{cover_id}"/>' if cover_id else ''}
  </metadata>
  <manifest>
    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>
{manifest_xml}
  </manifest>
  <spine toc="ncx">
{spine_xml}
  </spine>
</package>'''
            zf.writestr('OEBPS/content.opf', opf)

            # toc.ncx (for EPUB 2 compatibility)
            ncx = f'''<?xml version="1.0" encoding="UTF-8"?>
<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">
  <head>
    <meta name="dtb:uid" content="{uid}"/>
    <meta name="dtb:depth" content="1"/>
  </head>
  <docTitle>
    <text>{escape_html(title)}</text>
  </docTitle>
  <navMap>
{toc_xml}
  </navMap>
</ncx>'''
            zf.writestr('OEBPS/toc.ncx', ncx)

        return True

# ── EPUB source helpers ───────────────────────────────────────────────────────

_NCX_NS = {'n': 'http://www.daisy.org/z3986/2005/ncx/'}
_MEDIA_TYPES = {'jpg': 'image/jpeg', 'png': 'image/png', 'gif': 'image/gif',
                'svg': 'image/svg+xml', 'webp': 'image/webp'}

def _epub_image_files(doc: Document) -> Dict[str, tuple]:
    """Map each image name to (href, media_type, is_cover) for the EPUB package.

    Source names are arbitrary (zip paths, data-URI digests, PDF page keys), so
    they are renamed to stable, portable filenames rather than trusted as paths.
    """
    files = {}
    for index, (name, info) in enumerate(doc.images.items()):
        if not info.get('data'):
            continue
        fmt = image_format(f"x.{info.get('format', 'jpg')}")
        href = f'images/img{index:04d}.{fmt}'
        files[name] = (href, _MEDIA_TYPES.get(fmt, 'image/jpeg'), name == 'cover')
    return files

def _zpath(base: str, href: str) -> str:
    """Resolve an href against a directory inside the zip.

    Hrefs in the OPF and NCX are URIs, so they are percent-encoded while the zip
    entries are not; without unquoting, any path with a space never matches.
    """
    href = unquote(href)
    return posixpath.normpath(posixpath.join(base, href)) if base else href

def _is_document(media_type: str, href: str) -> bool:
    """True for spine items holding (X)HTML; a spine may also list SVG or images."""
    if media_type:
        return 'html' in media_type or media_type == 'application/x-dtbook+xml'
    return href.lower().rsplit('.', 1)[-1] in ('xhtml', 'html', 'htm', 'xml')

def _decode(raw: bytes):
    """UTF-8 text (a byte-order mark dropped), or the bytes so the parser honours a declared encoding."""
    try:
        return raw.decode('utf-8-sig')
    except UnicodeDecodeError:
        return raw

def _text(el) -> str:
    return ' '.join(''.join(el.itertext()).split())

def _read_metadata(opf, ns: dict) -> Dict[str, str]:
    """Title, authors, language and the descriptive fields, whitespace normalised.

    Every creator credited as author is kept (joined with ' & '); translators,
    editors and illustrators are left out when the package marks their role.
    """
    meta: Dict[str, str] = {}
    for tag, key in [('dc:title', 'title'), ('dc:language', 'language'), ('dc:publisher', 'publisher'),
                     ('dc:subject', 'subject'), ('dc:date', 'date'), ('dc:description', 'description')]:
        value = next((_text(el) for el in opf.findall(f'.//{tag}', ns) if _text(el)), '')
        if value:
            meta[key] = value
    if meta.get('description'):
        meta['description'] = ' '.join(BeautifulSoup(meta['description'], 'html.parser').get_text(' ').split())

    roles = {(m.get('refines') or '').lstrip('#'): (m.text or '').strip().lower()
             for m in opf.findall('.//opf:meta[@property="role"]', ns)}
    creators = [(el, _text(el)) for el in opf.findall('.//dc:creator', ns) if _text(el)]
    authors: List[str] = []
    for el, name in creators:
        role = (el.get(f"{{{ns['opf']}}}role") or roles.get(el.get('id') or '', '')).strip().lower()
        if role in ('', 'aut') and name not in authors:
            authors.append(name)
    if authors or creators:
        meta['author'] = ' & '.join(authors) if authors else creators[0][1]
    return meta

def _cover_id(opf, ns: dict, manifest: dict, media_types: dict):
    """Manifest id of the cover image: EPUB 2 meta, EPUB 3 property, then a manifest image named cover."""
    images = [i for i in manifest if media_types.get(i, '').startswith('image/')]
    meta = opf.find('.//opf:metadata/opf:meta[@name="cover"]', ns)
    content = meta.get('content') if meta is not None else None
    if content in images:
        return content
    by_href = [i for i in images if content and manifest[i] == content]
    if by_href:
        return by_href[0]
    for item in opf.findall('.//opf:manifest/opf:item', ns):
        if 'cover-image' in (item.get('properties') or '').split() and item.get('id') in images:
            return item.get('id')
    for field in (lambda i: i, lambda i: posixpath.basename(manifest[i])):
        named = [i for i in images if 'cover' in field(i).lower()]
        if named:
            return named[0]
    return None

def _anchor(base: str, href: str) -> str:
    """An href as an anchor key: the zip path, plus the fragment when there is one."""
    target, _, fragment = href.partition('#')
    path = _zpath(base, target)
    return f'{path}#{unquote(fragment)}' if fragment else path

def _nav_document(zf, opf, ns: dict, base_dir: str):
    """The EPUB 3 navigation document as (soup, its directory), or (None, '')."""
    for item in opf.findall('.//opf:manifest/opf:item', ns):
        if 'nav' in (item.get('properties') or '').split() and item.get('href'):
            nav_path = _zpath(base_dir, item.get('href'))
            try:
                return BeautifulSoup(_decode(zf.read(nav_path)), 'html.parser'), posixpath.dirname(nav_path)
            except KeyError:
                warnings.warn(f"Navigation document {nav_path} is missing from the EPUB", stacklevel=2)
            break
    return None, ''

_LANDMARK_TYPES = {'toc': 'toc', 'text': 'text', 'start': 'text', 'bodymatter': 'text'}

def _read_landmarks(zf, opf, ns: dict, base_dir: str) -> Dict[str, str]:
    """The book's own contents page and start of text, from the EPUB 2 guide or EPUB 3 landmarks."""
    found: Dict[str, str] = {}
    for ref in opf.findall('.//opf:guide/opf:reference', ns):
        kind = _LANDMARK_TYPES.get((ref.get('type') or '').lower())
        if kind and ref.get('href') and kind not in found:
            found[kind] = _anchor(base_dir, ref.get('href'))
    soup, nav_dir = _nav_document(zf, opf, ns, base_dir)
    nav = soup.find('nav', attrs={'epub:type': 'landmarks'}) if soup is not None else None
    for a in nav.find_all('a', href=True) if nav is not None else ():
        for kind in (_LANDMARK_TYPES.get(t) for t in str(a.get('epub:type') or '').lower().split()):
            if kind and kind not in found:
                found[kind] = _anchor(nav_dir, str(a['href']))
    return found

def _stylesheet_loader(zf):
    """Return load(doc_path, href) -> CSS text or None, reading each sheet once."""
    cache: Dict[str, Any] = {}

    def load(doc_path: str, href: str):
        path = _zpath(posixpath.dirname(doc_path), href.split('#')[0].split('?')[0])
        if path not in cache:
            try:
                cache[path] = _decode(zf.read(path))
                if isinstance(cache[path], bytes):
                    cache[path] = cache[path].decode('latin-1')
            except KeyError:
                cache[path] = None
        return cache[path]

    return load

def _image_resolver(zf, doc_path: str):
    """Return a resolver mapping an <img> src to (name, data, format)."""
    base = posixpath.dirname(doc_path)

    def resolve(href: str):
        if href.startswith('data:'):
            return data_uri_image(href)
        path = _zpath(base, href.split('#')[0].split('?')[0])
        try:
            data = zf.read(path)
        except KeyError:
            warnings.warn(f"Image {path} is missing from the EPUB", stacklevel=2)
            return None
        return path, data, image_format(path)

    return resolve

def _read_toc(zf, opf, ns: dict, manifest: dict, base_dir: str) -> List[Dict[str, Any]]:
    """Read the book's own navigation into flat entries (label, src, fragment, level)."""
    entries: List[Dict[str, Any]] = []

    spine = opf.find('.//opf:spine', ns)
    ncx_id = spine.get('toc') if spine is not None else None
    if not ncx_id:
        for item in opf.findall('.//opf:manifest/opf:item', ns):
            if item.get('media-type') == 'application/x-dtbncx+xml':
                ncx_id = item.get('id')
                break

    if ncx_id and ncx_id in manifest:
        ncx_path = _zpath(base_dir, manifest[ncx_id])
        ncx_dir = posixpath.dirname(ncx_path)
        try:
            nav_map = etree.fromstring(zf.read(ncx_path)).find('n:navMap', _NCX_NS)
        except (KeyError, etree.XMLSyntaxError) as error:
            warnings.warn(f"Unreadable NCX {ncx_path} ({error}); trying the EPUB 3 navigation", stacklevel=2)
            nav_map = None

        def walk(node, level):
            for np in node.findall('n:navPoint', _NCX_NS):
                label = np.find('n:navLabel/n:text', _NCX_NS)
                content = np.find('n:content', _NCX_NS)
                src = content.get('src') if content is not None else None
                if label is not None and src:
                    target, _, fragment = src.partition('#')
                    entries.append({'label': (label.text or '').strip(),
                                    'src': _zpath(ncx_dir, target),
                                    'fragment': unquote(fragment), 'level': level})
                walk(np, level + 1)

        if nav_map is not None:
            walk(nav_map, 0)

    if entries:
        return entries

    soup, nav_dir = _nav_document(zf, opf, ns, base_dir)
    nav = (soup.find('nav', attrs={'epub:type': 'toc'}) or soup.find('nav')) if soup is not None else None
    for a in nav.find_all('a', href=True) if nav is not None else ():
        target, _, fragment = str(a['href']).partition('#')
        entries.append({'label': a.get_text().strip(),
                        'src': _zpath(nav_dir, target), 'fragment': unquote(fragment),
                        'level': max(len(a.find_parents('ol')) - 1, 0)})
    return entries

