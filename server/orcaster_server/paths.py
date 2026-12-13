"""App-relative request paths, shared by the middlewares and the error handlers."""


def strip_root_path(path: str, root_path: str) -> str:
    """`path` without the `root_path` prefix, the path with which routes are declared.

    The `root_path` loses its trailing slash before the comparison, and only a
    prefix of whole segments is stripped: with `root_path="/pre"` the path
    `/prefix/x` is not under it and comes back unchanged. If the proxy already
    stripped the prefix, there is nothing to strip and this is the identity.
    """
    root = (root_path or "").rstrip("/")
    if root and path.startswith(root):
        rest = path[len(root) :]
        if rest.startswith("/"):
            return rest
        if rest == "":
            return "/"
    return path


def is_api_v1_path(path: str) -> bool:
    """True for the public JSON API (`/api/v1` and below), given an app-relative path."""
    return path == "/api/v1" or path.startswith("/api/v1/")
