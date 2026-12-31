"""The control panel's styles, scripts and pictures, so that browsers always use the current ones.

A browser may keep using a file it has stored, without asking. After an update it would show the new
page in the old style. So templates name each file with a mark of its content: another content is
another address. For what scripts name themselves, the browser is told to ask first.
"""
import hashlib
import re
from functools import lru_cache
from pathlib import Path

from jinja2.ext import Extension
from starlette.staticfiles import StaticFiles

STATIC = Path(__file__).parent / "static"
_NAMED = re.compile(r"/admin/static/([\w.-]+(?:/[\w.-]+)*)")


@lru_cache(maxsize=None)
def mark(name: str) -> str:
    return hashlib.sha256((STATIC / name).read_bytes()).hexdigest()[:12]


class Marked(Extension):
    """Adds the marks when a template is read, so that no template can forget one."""

    def preprocess(self, source, name, filename=None):
        return _NAMED.sub(lambda file: f"{file[0]}?v={mark(file[1])}", source)


class Assets(StaticFiles):
    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["cache-control"] = "no-cache"
        return response
