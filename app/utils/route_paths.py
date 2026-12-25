"""A route's path from its name, with each path value encoded.

Starlette's `url_path_for` puts a path value in as it is. A camera's id is the Protect console's own text
and its name the owner's: a `#` or `?` in one ends the path there, and a browser reads a backslash as
a slash, so the link opens another page. Every link a view builds goes through here.
"""

from collections.abc import Callable
from urllib.parse import quote

from fastapi import FastAPI


def route_paths(app: FastAPI) -> Callable[..., str]:
    """`app.url_path_for`, encoding the path values: a route NAME and its values -> the path."""

    def path_for(name: str, /, **path_params: object) -> str:
        encoded = {
            key: quote(str(value), safe="") for key, value in path_params.items()
        }
        return str(app.url_path_for(name, **encoded))

    return path_for
