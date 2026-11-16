"""URL normalization: one known page = one row in crawl.urls."""
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_PREFIXES = ("utm_", "fbclid", "gclid", "mc_", "_hs", "yclid", "msclkid")


def normalize(url: str) -> str:
    """Lower-case scheme/host, drop default port, fragment and tracking params, sort query."""
    s = urlsplit(url.strip())
    scheme = s.scheme.lower() or "https"
    host = (s.hostname or "").lower()
    port = s.port
    netloc = host if port is None or (scheme, port) in {("http", 80), ("https", 443)} else f"{host}:{port}"
    path = s.path or "/"
    query = [(k, v) for k, v in parse_qsl(s.query, keep_blank_values=True)
             if not k.lower().startswith(TRACKING_PREFIXES)]
    query.sort()
    return urlunsplit((scheme, netloc, path, urlencode(query, safe=":/"), ""))


def domain(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()
