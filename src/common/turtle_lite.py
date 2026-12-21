"""common/turtle_lite.py -- a small, strict Turtle reader and writer for the platform's own RDF files
(2026-12-21, one governed scheme, pipeline stages 2-6).

Why not rdflib: rdflib is not a dependency of any image, and the runner image copies only src/common/.
Measured on the box on 2026-12-21 (scratch venv, not installed anywhere): see
docs/SECOND_BRAIN_ONTOLOGY_2026-12-21.md, section "Load". This reader covers the Turtle subset that the
platform writes itself:

  * @prefix lines, full IRIs <...>, prefixed names (sb:Council), the keyword "a";
  * string literals "..." with \\ \" \n \t escapes, an optional @lang tag or ^^datatype;
  * integers, decimals and the booleans true / false;
  * predicate lists with ";" and object lists with ",";
  * blank-node property lists [ ... ], labelled blank nodes _:x and collections ( ... ), as SHACL and OWL
    use them.

It refuses anything else (long strings, @base, relative IRIs, anonymous "[]" subjects with no
properties are allowed). A refusal raises TurtleError with the line number. The point is a parse that is
exact for our files and loud for anything it does not understand, not a full Turtle 1.1 parser. The
relay post-check also runs the host's `rapper` on the same files.

Terms in the output:
  * an IRI is the full IRI string, for example "http://www.w3.org/2004/02/skos/core#Concept";
  * a blank node is "_:b<n>" (anonymous) or "_:l<label>" (labelled _:label in the file);
  * a literal is a Literal(value, lang, datatype) named tuple (datatype is a full IRI or None).
"""
from __future__ import annotations

import re
from typing import NamedTuple

RDF = "http://www.w3.org/1999/02/22-rdf-syntax-ns#"
XSD = "http://www.w3.org/2001/XMLSchema#"


class TurtleError(ValueError):
    pass


class Literal(NamedTuple):
    value: str
    lang: str | None = None
    datatype: str | None = None


Triple = tuple[str, str, "str | Literal"]

_TOKEN_RE = re.compile(r"""
    (?P<ws>[ \t\r]+)
  | (?P<nl>\n)
  | (?P<comment>\#[^\n]*)
  | (?P<iri><[^<>"{}|^`\\\s]*>)
  | (?P<string>"(?:[^"\\\n]|\\.)*")
  | (?P<langtag>@[a-zA-Z]+(?:-[a-zA-Z0-9]+)*)
  | (?P<dtmark>\^\^)
  | (?P<number>[+-]?(?:\d+\.\d+|\d+))(?![A-Za-z_:])
  | (?P<bnode>_:[A-Za-z0-9_]+)
  | (?P<pname>(?:[A-Za-z][A-Za-z0-9_-]*)?:(?:[A-Za-z0-9_](?:[A-Za-z0-9_.-]*[A-Za-z0-9_-])?)?)
  | (?P<word>[A-Za-z_][A-Za-z0-9_]*)
  | (?P<punct>[.;,\[\]()])
""", re.X)

_ESCAPES = {"\\\\": "\\", '\\"': '"', "\\n": "\n", "\\t": "\t", "\\r": "\r", "\\'": "'"}


def _unescape(body: str) -> str:
    return re.sub(r"\\[\\\"ntr']", lambda m: _ESCAPES[m.group(0)], body)


def _tokens(text: str) -> list[tuple[str, str, int]]:
    out: list[tuple[str, str, int]] = []
    pos, line = 0, 1
    while pos < len(text):
        m = _TOKEN_RE.match(text, pos)
        if not m:
            raise TurtleError(f"line {line}: cannot read {text[pos:pos + 30]!r}")
        kind = m.lastgroup
        val = m.group(0)
        if kind == "nl":
            line += 1
        elif kind not in ("ws", "comment"):
            out.append((kind, val, line))
        pos = m.end()
    return out


class _Parser:
    def __init__(self, text: str):
        self.toks = _tokens(text)
        self.i = 0
        self.prefixes: dict[str, str] = {}
        self.triples: list[Triple] = []
        self._bn = 0

    def peek(self) -> tuple[str, str, int] | None:
        return self.toks[self.i] if self.i < len(self.toks) else None

    def take(self, want: str | None = None) -> tuple[str, str, int]:
        t = self.peek()
        if t is None:
            raise TurtleError("unexpected end of file")
        if want is not None and t[1] != want:
            raise TurtleError(f"line {t[2]}: expected {want!r}, got {t[1]!r}")
        self.i += 1
        return t

    def bnode(self) -> str:
        self._bn += 1
        return f"_:b{self._bn}"

    def iri(self, tok: tuple[str, str, int]) -> str:
        kind, val, line = tok
        if kind == "iri":
            body = val[1:-1]
            if ":" not in body:
                raise TurtleError(f"line {line}: relative IRI {val} is not supported")
            return body
        if kind == "pname":
            pfx, _, local = val.partition(":")
            if pfx not in self.prefixes:
                raise TurtleError(f"line {line}: undeclared prefix {pfx!r}")
            return self.prefixes[pfx] + local
        if kind == "word" and val == "a":
            return RDF + "type"
        raise TurtleError(f"line {line}: expected an IRI, got {val!r}")

    def node(self, tok: tuple[str, str, int]) -> str:
        """A subject or object that is an IRI or a labelled blank node (_:x keeps its label, prefixed _:l)."""
        if tok[0] == "bnode":
            return "_:l" + tok[1][2:]
        return self.iri(tok)

    def parse(self) -> list[Triple]:
        while self.peek() is not None:
            t = self.peek()
            if t[1] == "@prefix" or (t[0] == "langtag" and t[1] == "@prefix"):
                self.take()
                p = self.take()
                if p[0] != "pname" or not p[1].endswith(":"):
                    raise TurtleError(f"line {p[2]}: bad prefix name {p[1]!r}")
                iri = self.take()
                if iri[0] != "iri":
                    raise TurtleError(f"line {iri[2]}: a prefix needs a full IRI")
                self.prefixes[p[1][:-1]] = iri[1][1:-1]
                self.take(".")
                continue
            if t[0] == "langtag":
                raise TurtleError(f"line {t[2]}: directive {t[1]} is not supported")
            self.statement()
        return self.triples

    def statement(self) -> None:
        t = self.peek()
        if t[1] == "[":
            self.take("[")
            subj = self.bnode()
            if self.peek() and self.peek()[1] != "]":
                self.pred_obj_list(subj)
            self.take("]")
            if self.peek() and self.peek()[1] != ".":
                self.pred_obj_list(subj)
        else:
            subj = self.node(self.take())
            self.pred_obj_list(subj)
        self.take(".")

    def pred_obj_list(self, subj: str) -> None:
        while True:
            pred = self.iri(self.take())
            while True:
                self.triples.append((subj, pred, self.obj()))
                if self.peek() and self.peek()[1] == ",":
                    self.take(",")
                    continue
                break
            if self.peek() and self.peek()[1] == ";":
                while self.peek() and self.peek()[1] == ";":
                    self.take(";")
                nxt = self.peek()
                if nxt is None or nxt[1] in (".", "]"):
                    return
                continue
            return

    def obj(self):
        t = self.take()
        kind, val, line = t
        if kind == "string":
            text = _unescape(val[1:-1])
            nxt = self.peek()
            if nxt and nxt[0] == "langtag":
                self.take()
                return Literal(text, nxt[1][1:], None)
            if nxt and nxt[0] == "dtmark":
                self.take()
                return Literal(text, None, self.iri(self.take()))
            return Literal(text)
        if kind == "number":
            return Literal(val, None, XSD + ("decimal" if "." in val else "integer"))
        if kind == "word" and val in ("true", "false"):
            return Literal(val, None, XSD + "boolean")
        if val == "[":
            node = self.bnode()
            if self.peek() and self.peek()[1] != "]":
                self.pred_obj_list(node)
            self.take("]")
            return node
        if val == "(":
            items = []
            while self.peek() and self.peek()[1] != ")":
                items.append(self.obj())
            self.take(")")
            if not items:
                return RDF + "nil"
            head = cur = self.bnode()
            for n, item in enumerate(items):
                self.triples.append((cur, RDF + "first", item))
                rest = RDF + "nil" if n == len(items) - 1 else self.bnode()
                self.triples.append((cur, RDF + "rest", rest))
                cur = rest
            return head
        return self.node(t)


def parse(text: str) -> tuple[list[Triple], dict[str, str]]:
    """(triples, prefixes). Raises TurtleError on anything outside the supported subset."""
    p = _Parser(text)
    return p.parse(), dict(p.prefixes)


def collection(triples: list[Triple], head) -> list:
    """The members of an RDF collection that starts at `head`, in order."""
    first = {s: o for s, p, o in triples if p == RDF + "first"}
    rest = {s: o for s, p, o in triples if p == RDF + "rest"}
    out, cur, seen = [], head, set()
    while cur != RDF + "nil" and cur in first and cur not in seen:
        seen.add(cur)
        out.append(first[cur])
        cur = rest.get(cur, RDF + "nil")
    return out


def compact(term, prefixes: dict[str, str]) -> str:
    """A full IRI back to pfx:local when a prefix covers it (longest namespace first)."""
    if isinstance(term, Literal):
        return term.value
    for pfx, ns in sorted(prefixes.items(), key=lambda kv: -len(kv[1])):
        if term.startswith(ns) and term != ns:
            return f"{pfx}:{term[len(ns):]}"
    return term


# ── writing ─────────────────────────────────────────────────────────────────

def escape(s: str) -> str:
    return (s or "").replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n").replace("\r", "").replace("\t", " ")


def lit(s: str, lang: str | None = "en", datatype: str | None = None) -> str:
    """One Turtle string literal. datatype is a prefixed name such as xsd:dateTime."""
    if datatype:
        return f'"{escape(s)}"^^{datatype}'
    return f'"{escape(s)}"' + (f"@{lang}" if lang else "")


_LOCAL_RE = re.compile(r"[^A-Za-z0-9_-]+")


def local_name(text: str, limit: int = 80) -> str:
    """A safe local part for a prefixed name: letters, digits, '_' and '-' only, never empty."""
    v = _LOCAL_RE.sub("-", text or "").strip("-")[:limit].strip("-")
    return v or "x"


def block(subject: str, pairs: list[tuple[str, str]]) -> list[str]:
    """Turtle lines for one subject: `subject p1 o1 ;` ... `pn on .`. Empty when pairs is empty."""
    if not pairs:
        return []
    lines = [f"{subject} {pairs[0][0]} {pairs[0][1]} ;"]
    lines += [f"    {p} {o} ;" for p, o in pairs[1:]]
    lines[-1] = lines[-1][:-2] + " ."
    return lines
