"""Minimal CSS cascade for the properties that survive into ebook markup.

Books carry much of their formatting in stylesheets (``<span class="i">`` for
italics, ``display: none`` for hidden text, ``page-break-before`` for chapter
starts), so a reader that only looks at tags loses it. This resolves the few
properties the writers can express from tag, class, descendant/child and
inline-style rules. Selectors with ids, attributes or pseudo-classes are
skipped rather than guessed at, and @-rule blocks (@media, @font-face, @page)
are ignored.
"""

import re
from functools import lru_cache
from typing import Any, Dict, List, NamedTuple, Optional, Tuple

_COMMENT = re.compile(r'/\*.*?\*/', re.S)
_COMPOUND = re.compile(r'([a-z][a-z0-9]*|\*)?((?:\.[\w-]+)*)', re.I)
_MONOSPACE = ('monospace', 'courier', 'consolas', 'menlo', 'monaco', 'lucida console', 'source code')
_ALIGN = {'center': 'center', 'right': 'right', 'end': 'right', 'left': 'left', 'start': 'left',
          'justify': 'justify'}

Compound = Tuple[Optional[str], frozenset]  # tag (None = any), classes


class Rule(NamedTuple):
    tag: Optional[str]
    classes: frozenset
    chain: Tuple[Tuple[str, Compound], ...]  # (combinator, compound) outwards from the subject
    specificity: Tuple[int, int]
    flags: Dict[str, Any]


def declarations(text: str) -> Dict[str, Any]:
    """Translate a declaration block into formatting flags (only those it sets)."""
    props: Dict[str, str] = {}
    for decl in text.split(';'):
        name, sep, value = decl.partition(':')
        if sep:
            props[name.strip().lower()] = value.replace('!important', '').strip().lower()

    flags: Dict[str, Any] = {}
    font = props.get('font', '')
    words = font.split()
    weight = props.get('font-weight') or next((t for t in words if t in ('bold', 'bolder') or t.isdigit()), '')
    if weight:
        flags['bold'] = weight in ('bold', 'bolder') or (weight.isdigit() and int(weight) >= 600)
    style = props.get('font-style') or next((t for t in words if t in ('italic', 'oblique')), '')
    if style:
        flags['italic'] = style in ('italic', 'oblique')
    family = props.get('font-family') or font
    if family:
        flags['mono'] = any(name in family for name in _MONOSPACE)
    decoration = props.get('text-decoration-line') or props.get('text-decoration')
    if decoration:
        flags['underline'] = 'underline' in decoration
        flags['strike'] = 'line-through' in decoration
    vertical = props.get('vertical-align')
    if vertical in ('super', 'sub', 'baseline'):
        flags['sup'], flags['sub'] = vertical == 'super', vertical == 'sub'
    if props.get('text-align') in _ALIGN:
        flags['align'] = _ALIGN[props['text-align']]
    if 'display' in props:
        flags['hidden'] = props['display'] == 'none'
    for prop, flag in (('page-break-before', 'break_before'), ('break-before', 'break_before'),
                       ('page-break-after', 'break_after'), ('break-after', 'break_after')):
        if prop in props:
            flags[flag] = props[prop] in ('always', 'page', 'left', 'right', 'recto', 'verso')
    return flags


def _strip_at_rules(css: str) -> str:
    """Drop @-rules, including nested blocks such as @media { ... { } }.

    Only an '@' that starts a statement counts: one inside a value, such as
    ``url(cover@2x.png)``, is ordinary text.
    """
    out, i, n = [], 0, len(css)
    while i < n:
        at = css.find('@', i)
        if at < 0:
            out.append(css[i:])
            break
        before = at - 1
        while before >= 0 and css[before].isspace():
            before -= 1
        if before >= 0 and css[before] not in '};{':
            out.append(css[i:at + 1])
            i = at + 1
            continue
        out.append(css[i:at])
        semi, brace = css.find(';', at), css.find('{', at)
        if brace < 0 or (0 <= semi < brace):
            i = n if semi < 0 else semi + 1
            continue
        depth, j = 0, brace
        while j < n:
            depth += {'{': 1, '}': -1}.get(css[j], 0)
            j += 1
            if depth == 0:
                break
        i = j
    return ''.join(out)


def _compound(text: str) -> Optional[Compound]:
    match = _COMPOUND.fullmatch(text)
    if not match or not (match.group(1) or match.group(2)):
        return None
    tag = match.group(1).lower() if match.group(1) and match.group(1) != '*' else None
    return tag, frozenset(c for c in match.group(2).split('.') if c)


def _selector(text: str) -> Optional[Tuple[Compound, Tuple[Tuple[str, Compound], ...]]]:
    """Split 'div.note > p em' into its subject and the chain of ancestors it requires."""
    tokens = re.findall(r'>|[^\s>]+', text)
    compounds: List[Compound] = []
    combinators: List[str] = []
    pending = ' '
    for token in tokens:
        if token == '>':
            if not compounds or pending == '>':
                return None
            pending = '>'
            continue
        part = _compound(token)
        if part is None:
            return None
        if compounds:
            combinators.append(pending)
        compounds.append(part)
        pending = ' '
    if not compounds or pending == '>':
        return None
    chain = tuple(zip(reversed(combinators), reversed(compounds[:-1])))
    return compounds[-1], chain


@lru_cache(maxsize=32)
def parse_stylesheet(css: str) -> Tuple[Rule, ...]:
    """Parse a stylesheet into rules in source order."""
    rules: List[Rule] = []
    for selectors, body in re.findall(r'([^{}]+)\{([^{}]*)\}', _strip_at_rules(_COMMENT.sub('', css))):
        flags = declarations(body)
        if not flags:
            continue
        for selector in selectors.split(','):
            parsed = _selector(selector.strip())
            if parsed is None:
                continue
            (tag, classes), chain = parsed
            parts = [(tag, classes)] + [compound for _, compound in chain]
            specificity = (sum(len(c) for _, c in parts), sum(1 for t, _ in parts if t))
            rules.append(Rule(tag, classes, chain, specificity, flags))
    return tuple(rules)


def _classes(el) -> List[str]:
    classes = el.get('class') or []
    return classes.split() if isinstance(classes, str) else list(classes)


def _matches(el, compound: Compound) -> bool:
    tag, classes = compound
    name = getattr(el, 'name', None)
    if not name or name == '[document]' or (tag is not None and tag != name):
        return False
    return classes <= set(_classes(el))


def _chain_matches(el, chain) -> bool:
    node = el
    for combinator, compound in chain:
        node = node.parent
        if combinator == '>':
            if node is None or not _matches(node, compound):
                return False
            continue
        while node is not None and not _matches(node, compound):
            node = node.parent
        if node is None:
            return False
    return True


class Styles:
    """Resolve an element's own formatting flags from its stylesheets and style attribute."""

    def __init__(self, sheets: List[Tuple[Rule, ...]]):
        self._rules = [rule for sheet in sheets for rule in sheet]
        self._cache: Dict[tuple, Any] = {}

    def flags(self, el) -> Dict[str, Any]:
        """Flags set on this element by matching rules (by specificity, then order) and its style attribute."""
        classes = _classes(el)
        key = (el.name, tuple(classes))
        entry = self._cache.get(key)
        if entry is None:
            owned = set(classes)
            matched = [(rule.specificity, order, rule) for order, rule in enumerate(self._rules)
                       if (rule.tag is None or rule.tag == el.name) and rule.classes <= owned]
            ordered = [rule for *_, rule in sorted(matched, key=lambda m: m[:2])]
            if any(rule.chain for rule in ordered):
                entry = ordered
            else:
                entry = {}
                for rule in ordered:
                    entry.update(rule.flags)
            self._cache[key] = entry
        if isinstance(entry, list):
            resolved: Dict[str, Any] = {}
            for rule in entry:
                if not rule.chain or _chain_matches(el, rule.chain):
                    resolved.update(rule.flags)
            entry = resolved
        inline = el.get('style')
        if inline:
            return {**entry, **declarations(inline)}
        return entry
