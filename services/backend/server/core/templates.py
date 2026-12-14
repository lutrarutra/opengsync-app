import shlex
import time
from uuid import uuid4
from pathlib import Path
from datetime import datetime

import pandas as pd
import jinja2
from markupsafe import Markup, escape
from jinja2.utils import htmlsafe_json_dumps
from fastapi.routing import iter_route_contexts
from fastapi.templating import Jinja2Templates
from starlette.datastructures import URL

from opengsync_db import categories as C, models, units, __version__ as db_version

from .. import __version__
from . import context
from .search import SEARCH_KINDS
from .config import settings
from ..utils import barcodes
from ..utils.file_browser import file_icon

j2 = Jinja2Templates(env=jinja2.Environment(
    loader=jinja2.FileSystemLoader("/templates"),
    # .jinja2 holds the macros: escape them too, they print names, emails and index names
    autoescape=jinja2.select_autoescape(enabled_extensions=("html", "htm", "xml", "jinja2")),
    undefined=jinja2.StrictUndefined if settings.ENVIRONMENT != "prod" else jinja2.Undefined,
    # unset values render empty, not as the text "None" (e.g. "None bp", Special Requirements "None")
    finalize=lambda value: "" if value is None else value,
))

def format_timestamp(value: float, format: str = "%Y-%m-%d %H:%M"):
    """Unix time as a readable local-time string."""
    return datetime.fromtimestamp(value, tz=settings.TIMEZONE).strftime(format)

def format_datetime(value: datetime | None, format: str = "%Y-%m-%d %H:%M"):
    """Convert datetime to readable string. Empty when the value is missing.
    Naive values (e.g. seq run times parsed from instrument files) are already local time."""
    if value is None:
        return ""
    if value.tzinfo is None:
        return value.strftime(format)
    return value.astimezone(settings.TIMEZONE).strftime(format)

def format_short_date(value: datetime | None, format: str = "%-d. %b.", other_year_format: str = "%d.%m.%Y"):
    """Short date for the current year; full numeric date (with year) for other years."""
    if value is None:
        return ""
    if value.tzinfo is not None:
        value = value.astimezone(settings.TIMEZONE)
    if value.year != datetime.now(settings.TIMEZONE).year:
        format = other_year_format
    return value.strftime(format)

def weekday_name(value: int):
    return ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"][value]


def hs_string(value) -> Markup:
    """A hyperscript string literal for use inside an HTML attribute (``_="..."`` or ``_='...'``).

    Hyperscript does not understand JSON's \\uXXXX escapes (``| tojson`` turns ' into \\u0027, which it
    shows as 'u0027'), so only the backslash and the double quote are escaped for hyperscript. The literal
    is then HTML-escaped here, not left to autoescaping: ``.jinja2`` macros are not autoescaped, and a raw
    ' would end a single-quoted attribute. The browser decodes it before hyperscript parses it.
    """
    text = str(value).replace("\\", "\\\\").replace('"', '\\"').replace("\r", " ").replace("\n", " ")
    return escape(f'"{text}"')


def _json_default(value):
    """Values json can't encode that pandas/numpy leave in table data."""
    if hasattr(value, "item"):  # numpy scalar
        return value.item()
    if hasattr(value, "isoformat"):  # datetime, pd.Timestamp
        return value.isoformat()
    if pd.isna(value):  # pd.NA, NaT
        return None
    return str(value)


def js_data(value) -> Markup:
    """Data for a <script> block: JSON with <, >, & and ' escaped, so a value like '</script>' cannot end it.
    (``| safe`` on a Python list printed its repr, which let a cell value break out of the script.)"""
    def clean(v):
        if isinstance(v, float) and v != v:  # NaN -> null (not valid JSON)
            return None
        if isinstance(v, (list, tuple)):
            return [clean(x) for x in v]
        return v
    return htmlsafe_json_dumps(clean(value), default=_json_default)


def filesize(value: int | float):
    """Convert bytes to human readable format"""
    for unit in ['B', 'KB', 'MB', 'GB', 'TB']:
        if value < 1024.0:
            if unit == 'B':
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} PB"

def format_markdown(value: str) -> str:
    from ..utils.io import render_markdown
    return Markup(render_markdown(value))

def m_reads(value: float | int | None) -> str:
    """Million reads for display: one decimal at most ("12.5", "400"), thousands grouped with a narrow no-break
    space so they read easily and never split over lines ("12 595")."""
    if value is None or value != value:  # None or NaN
        return ""
    value = round(float(value), 1)
    text = f"{value:,.1f}" if value % 1 else f"{int(value):,}"
    return text.replace(",", "\u202f")

def _wrap_width(tokens: list[str], max_lines: int, break_tokens: bool) -> int:
    """The fewest characters per line at which the browser's greedy wrapping fits ``tokens`` (breakable after each)
    in ``max_lines`` lines. With ``break_tokens`` a token may also break anywhere (``overflow-wrap: anywhere``)."""
    width = max(1, -(-sum(len(t) for t in tokens) // max_lines))
    if not break_tokens:
        width = max(width, *(len(t) for t in tokens))
    while True:
        lines, used = 1, 0
        for token in tokens:
            if used + len(token) <= width:
                used += len(token)
                continue
            if used:
                lines, used = lines + 1, 0
            full_lines = (len(token) - 1) // width
            lines, used = lines + full_lines, len(token) - full_lines * width
        if lines <= max_lines:
            return width
        width += 1


def well_label(name: str | None) -> Markup:
    """A name in a plate well (static/style/plate.css): it breaks after underscores (<wbr>). --w1..--w4 give the
    characters per line it needs on 1..4 lines keeping the parts whole, --b2..--b4 breaking them anywhere; the CSS
    picks the largest font that fits."""
    tokens = [part + "_" for part in (name or "").split("_")]
    tokens[-1] = tokens[-1][:-1]
    tokens = [t for t in tokens if t] or [""]
    widths = [f"--w{k}: {_wrap_width(tokens, k, False)}" for k in range(1, 5)]
    widths += [f"--b{k}: {_wrap_width(tokens, k, True)}" for k in range(2, 5)]
    return Markup('<span class="plate-cell-text" style="{}">{}</span>').format(
        "; ".join(widths), Markup("<wbr>").join(escape(t) for t in tokens)
    )


j2.env.filters["well_label"] = well_label
j2.env.filters["format_timestamp"] = format_timestamp
j2.env.filters["format_datetime"] = format_datetime
j2.env.filters["format_short_date"] = format_short_date
j2.env.filters["format_markdown"] = format_markdown
j2.env.filters["weekday_name"] = weekday_name
j2.env.filters["filesize"] = filesize
j2.env.filters["m_reads"] = m_reads
j2.env.filters["hs_string"] = hs_string
j2.env.filters["js_data"] = js_data


def format_iso(value: str | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return "<error formatting time>"
    # naive ISO strings (older JSON values) were written in local time
    dt = dt.replace(tzinfo=settings.TIMEZONE) if dt.tzinfo is None else dt.astimezone(settings.TIMEZONE)
    return dt.strftime(fmt)

def from_timestamp(value: str | None, fmt: str = "%Y-%m-%d %H:%M") -> str:
    if not value:
        return ""
    try:
        dt = datetime.fromtimestamp(float(value), tz=settings.TIMEZONE)
    except ValueError:
        return "<error formatting time>"
    return dt.strftime(fmt)

def time_ago(value: float | int | None) -> str:
    """Unix time as a short relative time ("5 min ago"); the exact time belongs in a title attribute."""
    if not value:
        return "never"
    seconds = max(0, int(time.time() - float(value)))
    if seconds < 60:
        return "just now"
    if seconds < 3600:
        return f"{seconds // 60} min ago"
    if seconds < 2 * 86400:
        return f"{seconds // 3600} h ago"
    if seconds < 60 * 86400:
        return f"{seconds // 86400} days ago"
    return from_timestamp(value, "%Y-%m-%d")

def bytes_to_human(size: int | None) -> str:
    if size is None or size < 0:
        return ""
    
    for unit in ["B", "KB", "MB", "GB", "TB"]:
        if size < 1024:  #type: ignore
            if unit == "B":
                return f"{size} {unit}"
            return f"{size:.2f} {unit}"
        size /= 1024  #type: ignore
    return f"{size:.2f} PB"

def replace_substrings(s: str, replacements: dict[str, str]) -> str:
    for old, new in sorted(replacements.items(), key=lambda x: len(x[0]), reverse=True):
        s = s.replace(old, new)
    return s

def root_name(path: str | Path) -> str:
    return Path(path).parts[0] if Path(path).parts else ""

def shell_quote(s) -> str:
    return shlex.quote(str(s))

j2.env.filters["format_iso"] = format_iso
j2.env.filters["from_timestamp"] = from_timestamp
j2.env.filters["time_ago"] = time_ago
j2.env.filters["file_icon"] = file_icon
j2.env.filters["bytes_to_human"] = bytes_to_human
j2.env.filters["replace_substrings"] = replace_substrings
j2.env.filters["root_name"] = root_name
j2.env.filters["shell_quote"] = shell_quote

def tab_count(count, total=None) -> Markup:
    """Badge for counts in tab handles: ``tab_count(n)`` or ``tab_count(done, total)`` for checklists."""
    try:
        n = int(count)
    except (TypeError, ValueError):
        n = 0
    if total is not None:
        state = "done" if n >= int(total) else "pending"
        return Markup(f'<span class="tab-count tab-count-{state}">{n}/{escape(total)}</span>')
    zero = " tab-count-zero" if n == 0 else ""
    return Markup(f'<span class="tab-count{zero}">{n}</span>')


j2.env.globals["tab_count"] = tab_count

# ─── Globals ported from add_context ───
j2.env.globals["app_version"] = __version__
# The API is served by this backend, so it shares the app's version.
j2.env.globals["api_version"] = __version__
j2.env.globals["db_version"] = db_version
j2.env.globals["debug"] = settings.ENVIRONMENT == "dev"

# Categories — whole module injected so templates use C.EnumName
j2.env.globals["C"] = C
j2.env.globals["SEARCH_KINDS"] = SEARCH_KINDS

# Utilities
j2.env.globals["isna"] = pd.isna
j2.env.globals["notna"] = pd.notna
j2.env.globals["index_badge_class"] = barcodes.index_badge_class
j2.env.globals["units"] = units
j2.env.globals["uuid4"] = uuid4
j2.env.globals["hasattr"] = hasattr
j2.env.globals["SpreadSheetErrors"] = [
    # ssc.InvalidCellValue(""),
    # ssc.MissingCellValue(""),
    # ssc.DuplicateCellValue(""),
]

def prioritize_current_user(users: list[models.User], current_user: models.User) -> list[models.User]:
    return sorted(
        users,
        key=lambda user: 0 if user == current_user else 1
    )

j2.env.filters["prioritize_current_user"] = prioritize_current_user


def middle_truncate(path: str, max_len: int = 100, tail_len: int = 50) -> tuple[str, str]:
    """Split a path into (beginning, end) for middle-ellipsis rendering.

    If the path fits within *max_len*, the second element is empty.
    Otherwise the first element is everything except the last *tail_len*
    characters, and the second element is those last *tail_len* characters.
    The tail is kept long so the filename/child side dominates.
    """
    if len(path) <= max_len:
        return (path, "")
    return (path[:-tail_len], path[-tail_len:])


j2.env.filters["middle_truncate"] = middle_truncate


@jinja2.pass_context
def url_for(ctx: jinja2.runtime.Context, name: str, **path_params) -> str:
    """Custom url_for that handles static files without needing request.url_for.
    
    Unlike Flask, Starlette's url_for only substitutes path parameters and
    ignores extra kwargs. This wrapper appends leftover kwargs as query params.
    """
    request = ctx.get("request")
    if request is not None:
        external = bool(path_params.pop("_external", False))
        for key in ("_scheme", "_anchor"):
            path_params.pop(key, None)

        normalized: dict = {}
        for key, value in path_params.items():
            if isinstance(value, Path):
                value = value.as_posix() if value.parts else ""
            if value is None or value == "" or value == ".":
                continue
            normalized[key] = value
        path_params = normalized

        route_param_names = _get_route_param_names(request.app.router, name, set(path_params.keys()))
        url_kwargs = {k: v for k, v in path_params.items() if k in route_param_names}
        query_kwargs = {k: v for k, v in path_params.items() if k not in route_param_names}

        # Version static assets by modification time so browsers fetch them again after they change
        if name == "static" and "v" not in query_kwargs:
            if (version := _static_version(request, str(path_params.get("filename", "")))) is not None:
                query_kwargs["v"] = version

        try:
            url = str(absolute_url_for(request, name, external=external, **url_kwargs))
        except Exception:
            if name == "static":
                filename = path_params.get("filename", "")
                root_path = request.scope.get("root_path", "").rstrip("/")
                url = f"{root_path}/static/{filename.lstrip('/')}"
                if "v" in query_kwargs:
                    url = f"{url}?v={query_kwargs['v']}"
                return url
            raise

        if query_kwargs:
            from urllib.parse import urlencode
            url = f"{url}?{urlencode(query_kwargs)}"

        return url
    raise RuntimeError(f"Cannot generate URL for '{name}' without a request context")

def _static_version(request, filename: str) -> int | None:
    """Modification time of a file served by the `static` mount, or None if it cannot be found."""
    for route in request.app.routes:
        if getattr(route, "name", None) == "static" and (directory := getattr(getattr(route, "app", None), "directory", None)):
            try:
                return int((Path(directory) / filename.lstrip("/")).stat().st_mtime)
            except OSError:
                return None
    return None

def absolute_url_for(request, name: str, *, external: bool = False, **path_params) -> URL:
    """Absolute URL of a route.

    With ``external`` (links that leave the app: emails, copy-paste commands) the configured
    ``external_base_url`` is used instead of the request's Host header, which the client
    controls. The reverse proxy prefix (``root_path``, from X-Forwarded-Prefix) is kept,
    unless the configured base already ends with it. Like legacy, a base without a scheme
    (``example.org``) gets ``https://``. Without that setting it falls back to the request,
    still forcing ``https`` outside dev (legacy used ``http`` only in debug).
    """
    base = settings.app_config.external_base_url if external else None
    if base:
        base = base.rstrip("/")
        if "://" not in base:
            base = f"https://{base}"
        root_path = request.scope.get("root_path", "").rstrip("/")
        if root_path and not base.endswith(root_path):
            base += root_path
        return URL(base + request.app.url_path_for(name, **path_params))
    url = request.url_for(name, **path_params)
    if external and settings.ENVIRONMENT != "dev":
        url = url.replace(scheme="https")
    return url

_route_param_cache: dict[tuple, set] = {}


def _get_route_param_names(router, name: str, provided: set[str] | None = None) -> set:
    """Extract path parameter names from a route by its name. Cached: scanning every route took ~0.5 ms per
    `url_for`, and a listing calls it once per row. The route count is part of the key, so routes added later
    (tests, startup order) are never missed."""
    key = (id(router), len(router.routes), name, frozenset(provided) if provided is not None else None)
    if (cached := _route_param_cache.get(key)) is None:
        cached = _route_param_cache[key] = _find_route_param_names(router, name, provided)
    return set(cached)


def _find_route_param_names(router, name: str, provided: set[str] | None) -> set:
    matches: list[set] = []
    for route in iter_route_contexts(router.routes):
        if route.name != name:
            continue
        params = set(getattr(route, "param_convertors", {}).keys())
        matches.append(params)
    if not matches:
        return set()
    if provided is None:
        return matches[0]
    exact = [params for params in matches if params == provided]
    if exact:
        return exact[0]
    subsets = [params for params in matches if params <= provided]
    if subsets:
        return max(subsets, key=len)
    return matches[0]

j2.env.globals["url_for"] = url_for

def render_template(template_name: str, include_request_context: bool = True, **kwargs) -> str:
    template: jinja2.Template = j2.get_template(template_name)
    if include_request_context:
        kwargs |= context.get_request_context()
    return template.render(**kwargs)
