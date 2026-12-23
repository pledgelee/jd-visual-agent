"""Verify that the site serves this release's built account frontend."""

import argparse
from html.parser import HTMLParser
from pathlib import Path
import ssl
from urllib.parse import quote, urlsplit
from urllib.request import urlopen


BUILD = Path(__file__).resolve().parents[1] / "frontend/dist"
ASSET_TYPES = {".js": ("text/javascript", "application/javascript"), ".css": ("text/css",)}


class AssetReferences(HTMLParser):
    def __init__(self):
        super().__init__()
        self.paths = set()

    def handle_starttag(self, tag, attrs):
        for attr, value in attrs:
            if attr in ("src", "href") and value and value.startswith("/app/assets/"):
                self.paths.add(value)


def verify(origin, *, ca_file=None):
    parts = urlsplit(origin)
    if (parts.scheme != "https" or not parts.hostname or parts.path not in ("", "/")
            or parts.username is not None or parts.query or parts.fragment):
        raise ValueError("Expected the site's HTTPS origin")
    origin = origin.rstrip("/")
    context = ssl.create_default_context(cafile=ca_file)
    index = (BUILD / "index.html").read_bytes()
    references = AssetReferences()
    references.feed(index.decode("utf-8"))
    assets = {
        "/app/" + quote(path.relative_to(BUILD).as_posix()): path
        for path in (BUILD / "assets").rglob("*") if path.is_file()
    }
    if not any(path.endswith(".js") for path in references.paths) or not references.paths.issubset(assets):
        raise ValueError("The built index must reference existing assets and a JavaScript entry point")

    def fetch(route, content_types, expected):
        url = origin + route
        with urlopen(url, timeout=10, context=context) as response:
            if response.status != 200 or response.geturl() != url or response.read() != expected:
                raise ValueError(f"{route} does not match the deployed build")
            if content_types and response.headers.get_content_type() not in content_types:
                raise ValueError(f"{route} has unexpected Content-Type {response.headers.get_content_type()}")

    fetch("/app", ("text/html",), index)
    fetch("/app/", ("text/html",), index)
    for route, path in sorted(assets.items()):
        fetch(route, ASSET_TYPES.get(path.suffix), path.read_bytes())
    return len(assets)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin")
    parser.add_argument("--ca-file", help="CA certificate for a staging TLS check")
    args = parser.parse_args()
    try:
        count = verify(args.origin, ca_file=args.ca_file)
    except (OSError, ValueError) as error:
        parser.exit(1, f"Frontend verification failed: {error}\n")
    print(f"/app, /app/ and {count} build assets verified at {args.origin}")


if __name__ == "__main__":
    main()
