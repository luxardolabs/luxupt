# luxarch:route-links asset v4 - DO NOT edit this marker line; it is how repo.emitted_assets_current knows your copy is current. Re-emit with `luxarch --emit route-links`.
"""The runtime net under fw.urls_from_route_names: template links and route names, against the LIVE
route table.

Save as `tests/test_route_links.py` and set the two EDIT THIS lines. luxarch reads the route table
statically; this imports the app and walks the one it actually serves, so a route registered where a
static reader cannot follow (a loop, a factory, a plugin) is seen too. Two checks:

- every literal `href` / `action` / `formaction` / `hx-*` path in a web template is served by a route
  for the method it sends (an `href` is a GET, a form's `action` its `method=`, `hx-post` a POST), slash
  for slash (`/x/` against a route `/x` is a 307 and a lost POST body, so it fails too). A macro's
  keyword named like an htmx attribute (`{{ select("c", hx_get="/x") }}`) is read as the attribute
  the macro renders (`hx-get`). A Jinja comment `{# … #}` never renders, so Jinja's own lexer drops
  it before the links are read. A template a `[templates].exempt` row of `.luxarch.toml` names (a
  component showcase whose example paths are demo values on the owner's word) is skipped, read as
  fw.urls_from_route_names reads it: the row's `page` (or `match`) found in the template's path, the
  target's own `[templates]` table or else the top-level one, of the fastapi-web target the
  template belongs to (the one whose `app` is the longest prefix of its resolved path);
- every route name resolves to ONE path within its Starlette namespace (a sub-app mounted with
  `name="blog"` resolves as `blog:<name>`). `url_path_for` returns the first route with a name, so a name
  shared by a web page and an API endpoint sends the page's links to the API, with no error. FastAPI's
  own docs routes (`openapi`, `swagger_ui_html`, …) are left out: an app does not name them.

It is the net while literal paths burn down (`luxarch --playbook url-in-view`), not the fix: the fix is
building each link from its route name in the view service.
"""

from __future__ import annotations

import importlib
import re
import tomllib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from jinja2 import Environment, TemplateSyntaxError

# --- EDIT THIS: how your app object is imported (the thing that owns the route table). ---
APP_IMPORT = "app.web.main:app"  # "package.module:attribute"
# --- EDIT THIS: the web template roots, relative to the repo root (not email or LLM templates). ---
TEMPLATE_ROOTS: tuple[str, ...] = ("app/templates/web",)

_LINK = re.compile(
    r"""\b(href|action|formaction|hx-(?:get|post|put|patch|delete|push-url|replace-url))\s*=\s*(["'])(/[^"'{]*)\2""",
    re.IGNORECASE,
)
# `hx_get="/x"`: a macro keyword the macro renders as `hx-get` (an `href=` keyword is `_LINK`'s)
_KWARG = re.compile(
    r"""(?<![\w.])(hx_(?:get|post|put|patch|delete|push_url|replace_url))\s*=(?!=)\s*(["'])(/[^"'{]*)\2""",
    re.IGNORECASE,
)
_FORM_METHOD = re.compile(r"""\bmethod\s*=\s*["']?(\w+)""", re.IGNORECASE)
_FASTAPI_OWN = frozenset(
    {"openapi", "swagger_ui_html", "swagger_ui_redirect", "redoc_html"}
)
_PARAM = re.compile(r"\{(\w+)(?::(\w+))?\}")
_REPO = Path(__file__).resolve().parents[1]
_UNREADABLE = (OSError, UnicodeDecodeError, tomllib.TOMLDecodeError)


def _app() -> Any:
    module, _, attr = APP_IMPORT.partition(":")
    return getattr(importlib.import_module(module), attr)


def _walk(
    routes: Any, prefix: str = "", ns: str = ""
) -> Iterator[tuple[str, str | None, frozenset[str]]]:
    """(full path, namespaced name, methods) for every route, through mounts and included routers."""
    for r in routes:
        inner = getattr(r, "original_router", None)
        if inner is not None:
            # FastAPI 0.141+ keeps an included router whole (a private `_IncludedRouter`): the
            # include's prefix is on its context, the router's own prefix is already in its routes'
            # paths. Older releases flatten the routes onto the app with full paths. An unread shape
            # makes a link read as dead (loud), never as served.
            pre = str(getattr(getattr(r, "include_context", None), "prefix", "") or "")
            yield from _walk(getattr(inner, "routes", []), prefix + pre, ns)
            continue
        path = prefix + str(getattr(r, "path", "") or "")
        children = getattr(r, "routes", None)
        if children:
            mount = getattr(
                r, "name", None
            )  # a NAMED mount namespaces its routes' names
            yield from _walk(children, path, f"{ns}{mount}:" if mount else ns)
        elif hasattr(r, "endpoint"):
            name = getattr(r, "name", None)
            methods = frozenset(getattr(r, "methods", None) or {"GET"})
            yield (
                path,
                (f"{ns}{name}" if name and name not in _FASTAPI_OWN else None),
                methods,
            )
        elif hasattr(
            r, "app"
        ):  # a mount with no route table of its own (StaticFiles): serves its prefix
            yield path.rstrip("/") + "/{rest:path}", None, frozenset({"GET"})


def _key_dir() -> Path | None:
    """The directory of the repo's `.luxarch.toml`: this file's repo root or the nearest one above it
    (an app under `apps/backend/`), never past the git checkout's root. With no checkout found, only
    the repo root itself."""
    checkout = next((d for d in (_REPO, *_REPO.parents) if (d / ".git").exists()), None)
    if checkout is None:
        return _REPO if (_REPO / ".luxarch.toml").is_file() else None
    for d in (_REPO, *_REPO.parents):
        if (d / ".luxarch.toml").is_file():
            return d
        if d == checkout:
            return None
    return None


_Exempt = tuple[Path, list[tuple[Path, list[str]]]]


def _exempt() -> _Exempt | None:
    """The key's directory and, per fastapi-web target, its resolved `app` dir and the `page` (or
    `match`) of each of its `[templates].exempt` rows: the target's own table, else the top-level one.
    No `.luxarch.toml`, or one that does not parse, exempts nothing."""
    root = _key_dir()
    if root is None:
        return None
    try:
        raw = tomllib.loads((root / ".luxarch.toml").read_text(encoding="utf-8"))
    except _UNREADABLE:
        return None
    targets = raw.get("target")
    out: list[tuple[Path, list[str]]] = []
    for target in targets if isinstance(targets, list) else []:
        if not isinstance(target, dict) or target.get("kind") != "fastapi-web":
            continue  # the rule reads [templates] for a fastapi-web target only
        section = target.get("templates")
        if not isinstance(section, dict):
            section = raw.get("templates")
        found = section.get("exempt") if isinstance(section, dict) else None
        rows = [
            text
            for row in (found if isinstance(found, list) else [])
            if isinstance(row, dict)
            and (text := str(row.get("page", "") or row.get("match", "") or ""))
        ]
        out.append(((root / str(target.get("app", "app"))).resolve(), rows))
    return root.resolve(), out


def _is_exempt(t: Path, exempt: _Exempt | None) -> bool:
    """Only the rows of the target the template belongs to: the one whose `app` is the longest
    prefix of its resolved path, as luxarch reads each template under one target."""
    if exempt is None:
        return False
    root, targets = exempt
    real = t.resolve()
    owners = [(app, rows) for app, rows in targets if real.is_relative_to(app)]
    if not owners or not real.is_relative_to(root):
        return False
    _app_dir, rows = max(owners, key=lambda o: len(o[0].parts))
    # luxarch reads the repo mounted at /repo, so a row is found in that same path
    shown = "/repo/" + real.relative_to(root).as_posix()
    return any(text in shown for text in rows)


def _pattern(path: str) -> re.Pattern[str]:
    parts, last = [], 0
    for m in _PARAM.finditer(path):
        parts.append(re.escape(path[last : m.start()]))
        parts.append(".+" if m.group(2) == "path" else "[^/]+")
        last = m.end()
    parts.append(re.escape(path[last:]))
    return re.compile("".join(parts) + r"\Z")


def _method(attr: str, line: str) -> str:
    attr = attr.lower().replace("_", "-")
    if attr.startswith("hx-") and attr not in ("hx-push-url", "hx-replace-url"):
        return attr[3:].upper()
    if attr in ("action", "formaction"):
        m = _FORM_METHOD.search(line)
        return m.group(1).upper() if m else "GET"
    return "GET"


def _uncommented(source: str) -> str:
    """The template with every Jinja comment blanked, on its own lines: Jinja's lexer (default
    delimiters) splits the source, and every other token is kept as written. A template the lexer
    refuses is read as written, so a link in it still counts."""
    out: list[str] = []
    line = 1
    try:
        for lineno, token, value in Environment(autoescape=True).lexer.tokeniter(
            source, None
        ):
            if (
                lineno > line
            ):  # whitespace control (`{%-`) drops newlines; keep the lexer's count
                out.append("\n" * (lineno - line))
                line = lineno
            if token in ("comment_begin", "comment", "comment_end"):
                continue
            out.append(value)
            line += value.count("\n")
    except TemplateSyntaxError:
        return source
    return "".join(out)


def _links() -> Iterator[tuple[str, int, str, str]]:
    exempt = _exempt()
    for root in TEMPLATE_ROOTS:
        for t in sorted((_REPO / root).rglob("*.html")):
            if _is_exempt(t, exempt):
                continue
            text = _uncommented(t.read_text(encoding="utf-8"))
            for i, line in enumerate(text.splitlines(), 1):
                for m in (*_LINK.finditer(line), *_KWARG.finditer(line)):
                    link = m.group(3).split("#", 1)[0].split("?", 1)[0]
                    if link and not link.startswith(("//", "/static/")):
                        yield (
                            str(t.relative_to(_REPO)),
                            i,
                            link,
                            _method(m.group(1), line),
                        )


def test_every_template_link_is_served_by_a_route() -> None:
    served = [(_pattern(p), methods) for p, _, methods in _walk(_app().routes)]
    assert served, f"no routes found on {APP_IMPORT}: fix APP_IMPORT"
    roots = [r for r in TEMPLATE_ROOTS if (_REPO / r).is_dir()]
    assert roots, f"none of TEMPLATE_ROOTS {TEMPLATE_ROOTS} exists: fix TEMPLATE_ROOTS"
    dead = [
        f"{f}:{i} {verb} {link}"
        for f, i, link, verb in _links()
        if not any(p.match(link) and verb in methods for p, methods in served)
    ]
    assert not dead, "template links no route serves (for that method):\n" + "\n".join(
        dead
    )


def test_every_route_name_resolves_to_one_path() -> None:
    by_name: dict[str, set[str]] = {}
    for path, name, _methods in _walk(_app().routes):
        if name:
            by_name.setdefault(name, set()).add(path)
    collisions = {n: sorted(ps) for n, ps in by_name.items() if len(ps) > 1}
    assert not collisions, (
        "route names shared by several paths (url_path_for returns the first):\n"
        + "\n".join(f"{n}: {', '.join(ps)}" for n, ps in sorted(collisions.items()))
    )
