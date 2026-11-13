"""A small CSS selector engine for picking the part of a page to compare (webwatch's `css` option), with no extra
dependencies. Supports type, #id, .class and [attr] / [attr=value] selectors, compounds of them (div.note#main), the
descendant (space) and child (>) combinators, and comma-separated groups. That covers "the release notes block" on
almost any page; anything fancier can use region_regex instead."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from html.parser import HTMLParser

VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}
_SIMPLE = re.compile(r"""([a-zA-Z][\w-]*|\*)?((?:[#.][\w-]+|\[[^\]]+\])*)$""")
_PART = re.compile(r"""#([\w-]+)|\.([\w-]+)|\[\s*([\w-]+)\s*(?:=\s*["']?([^"'\]]*)["']?)?\s*\]""")


class SelectorError(ValueError):
    pass


@dataclass
class Node:
    tag: str
    attrs: dict[str, str]
    parent: Node | None = None
    children: list[Node | str] = field(default_factory=list)

    def text(self) -> str:
        out: list[str] = []
        for c in self.children:
            out.append(c if isinstance(c, str) else c.html())
        return "".join(out)

    def html(self) -> str:
        attrs = "".join(f' {k}="{v}"' for k, v in self.attrs.items())
        return f"<{self.tag}{attrs}>{self.text()}</{self.tag}>"


class _Builder(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self.root = Node("#root", {})
        self.cur = self.root

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = Node(tag, {k: v or "" for k, v in attrs}, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_endtag(self, tag: str) -> None:
        n: Node | None = self.cur
        while n is not None and n.tag != tag:
            n = n.parent
        if n is not None and n.parent is not None:
            self.cur = n.parent

    def handle_data(self, data: str) -> None:
        self.cur.children.append(data)

    def handle_entityref(self, name: str) -> None:
        self.cur.children.append(f"&{name};")

    def handle_charref(self, name: str) -> None:
        self.cur.children.append(f"&#{name};")


def _compile_simple(text: str) -> tuple[str | None, list[tuple[str, str, str | None]]]:
    m = _SIMPLE.match(text)
    if not m or not text:
        raise SelectorError(f"unsupported selector part '{text}'")
    tag, rest = m.group(1), m.group(2)
    checks = []
    for p in _PART.finditer(rest):
        if p.group(1):
            checks.append(("id", p.group(1), None))
        elif p.group(2):
            checks.append(("class", p.group(2), None))
        else:
            checks.append(("attr", p.group(3), p.group(4)))
    return (None if tag in (None, "*") else tag.lower()), checks


def _matches(node: Node, simple: tuple[str | None, list[tuple[str, str, str | None]]]) -> bool:
    tag, checks = simple
    if tag and node.tag != tag:
        return False
    for kind, name, value in checks:
        if kind == "id" and node.attrs.get("id") != name:
            return False
        if kind == "class" and name not in node.attrs.get("class", "").split():
            return False
        if kind == "attr" and (name not in node.attrs or (value is not None and node.attrs[name] != value)):
            return False
    return True


def compile_selector(selector: str) -> list[list[tuple[str, tuple]]]:
    """Each group is a list of (combinator, simple selector), left to right. Raises SelectorError."""
    groups = []
    for group in selector.split(","):
        tokens = re.findall(r">|[^\s>]+", group.strip())
        if not tokens:
            raise SelectorError("empty selector")
        steps, comb = [], " "
        for t in tokens:
            if t == ">":
                comb = ">"
                continue
            steps.append((comb, _compile_simple(t)))
            comb = " "
        groups.append(steps)
    return groups


def _walk(node: Node):
    for c in node.children:
        if isinstance(c, Node):
            yield c
            yield from _walk(c)


def _match_chain(node: Node, steps: list[tuple[str, tuple]]) -> bool:
    comb, simple = steps[-1]
    if not _matches(node, simple):
        return False
    if len(steps) == 1:
        return True
    parent = node.parent
    if comb == ">":
        return parent is not None and _match_chain(parent, steps[:-1])
    while parent is not None and parent.tag != "#root":
        if _match_chain(parent, steps[:-1]):
            return True
        parent = parent.parent
    return False


def select(html: str, selector: str) -> list[str]:
    """The inner HTML of every element `selector` matches, in document order."""
    groups = compile_selector(selector)
    b = _Builder()
    b.feed(html)
    b.close()
    return [n.text() for n in _walk(b.root) if any(_match_chain(n, g) for g in groups)]
