"""The control panel's styles, scripts and pictures, so that browsers always use the current ones.

A browser may keep using a file it has stored, without asking. After an update it would show the new
page in the old style. So templates name each file with a mark of its content: another content is
another address. For what scripts name themselves, the browser is told to ask first.

The templates say Sauron. An organization can have its own name there, see src/branding.py.
"""
import hashlib
import re
from functools import lru_cache
from pathlib import Path

from jinja2.ext import Extension
from jinja2.lexer import Token
from starlette.staticfiles import StaticFiles

from src.branding import WORD

STATIC = Path(__file__).parent / "static"
_NAMED = re.compile(r"/admin/static/([\w.-]+(?:/[\w.-]+)*)")


@lru_cache(maxsize=None)
def mark(name: str) -> str:
    return hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]


class Marked(Extension):
    """Adds the marks when a template is read, so that no template can forget one."""

    def preprocess(self, source, name, filename=None):
        return _NAMED.sub(lambda file: f"{file[0]}?v={mark(file[1])}", source)


class Branded(Extension):
    """Puts the name of now wherever a template says Sauron, so that no template can forget it.

    It works on the template itself, in its text and in the texts it hands on. What gets into a page later stays as it is."""

    def filter_stream(self, stream):
        for token in stream:
            parts = re.split(f"({WORD})", token.value) if token.type in ("data", "string") else []
            if len(parts) < 2:
                yield token
                continue
            line, string = token.lineno, token.type == "string"
            if string:
                yield Token(line, "lparen", "(")
            for i, part in enumerate(parts):
                if i and string:
                    yield Token(line, "tilde", "~")
                if i % 2 == 0:
                    if part or string:
                        yield Token(line, token.type, part)
                    continue
                if not string:
                    yield Token(line, "variable_begin", "{{")
                yield Token(line, "name", "brand")
                yield Token(line, "dot", ".")
                yield Token(line, "name", "title" if part.isupper() else "name")
                if not string:
                    yield Token(line, "variable_end", "}}")
            if string:
                yield Token(line, "rparen", ")")


class Assets(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"
        return response
