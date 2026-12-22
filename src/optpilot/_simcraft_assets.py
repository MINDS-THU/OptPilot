"""Verify static live-view dependencies using only the bytes approved for launch.

The service can also generate resources dynamically. Those are exercised by the
live trial, never fetched or inferred from the author's workspace here.
"""
from html.parser import HTMLParser
from pathlib import PurePosixPath
import re
from urllib.parse import unquote, urlsplit


class _References(HTMLParser):
    def __init__(self):
        super().__init__()
        self.urls = []
        self.style = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "base" and "href" in values:
            raise ValueError("Use explicit local asset paths instead of an HTML base URL.")
        if tag == "style":
            self.style = True
        for key in (("src", "poster", "data") if tag == "object" else ("src", "poster")):
            if values.get(key):
                self.urls.append(values[key])
        if tag in ("image", "use") or (tag == "link" and
                set((values.get("rel") or "").lower().split()) &
                {"stylesheet", "icon", "preload", "modulepreload", "manifest"}):
            self.urls.append(values.get("href") or values.get("xlink:href") or "")
        if values.get("style"):
            self.urls.extend(_css(values["style"]))
        for key in ("srcset", "imagesrcset"):
            if values.get(key):
                self.urls.extend(_srcset(values[key]))

    def handle_endtag(self, tag):
        if tag == "style":
            self.style = False

    def handle_data(self, data):
        if self.style:
            self.urls.extend(_css(data))


def _srcset(text):
    # A comma inside a URL (e.g. data:image/png,...) is part of the URL.
    # After its descriptor, even an unspaced comma starts a new candidate.
    position = 0
    url = re.compile(r"[^,\s]\S*")
    while candidate := url.search(text, position):
        token = candidate.group()
        yield token.rstrip(",")
        position = candidate.end()
        if not token.endswith(","):
            separator = text.find(",", position)
            if separator < 0:
                break
            position = separator + 1


def _css(text):
    text = re.sub(r"/\*.*?\*/", "", text, flags=re.S)
    # Match imports with either a quoted string or a URL function. The URL
    # matcher handles the latter, including the form @import url("file.css").
    for match in re.finditer(r"""(?:url\(\s*|@import\s*(?=["']))(?:"([^"]*)"|'([^']*)'|([^\s)"']+))""",
                             text, re.I):
        yield next(s for s in match.groups() if s is not None)


def _resolve(source, value):
    value = value.strip()
    if not value or value.startswith("#") or value.lower().startswith("data:"):
        return None
    url = urlsplit(value)
    if url.scheme or url.netloc or value.startswith("//"):
        raise ValueError(f"Live assets must be local: {source}")
    path = unquote(url.path, errors="strict")
    if not path:
        return None
    parts = [] if path.startswith("/") else list(PurePosixPath(source).parent.parts)
    for part in path.split("/"):
        if part in ("", "."):
            continue
        if part == ".." and parts:
            parts.pop()
        elif part.startswith(".") or "\\" in part:
            raise ValueError(f"Asset escapes the declared live files: {source}")
        else:
            parts.append(part)
    return "/".join(parts)


def verify_live_assets(page, files):
    pending, visited = [page], set()
    while pending:
        name = pending.pop()
        if name in visited:
            continue
        visited.add(name)
        suffix = PurePosixPath(name).suffix.lower()
        if suffix not in (".html", ".htm", ".css"):
            continue
        text = files[name].decode("utf-8-sig")
        if suffix == ".css":
            urls = _css(text)
        else:
            parser = _References()
            parser.feed(text)
            parser.close()
            urls = parser.urls
        for value in urls:
            path = _resolve(name, value)
            if path is None:
                continue
            if path not in files:
                raise ValueError(f"Missing live resource {path!r} referenced by {name!r}. Declare it in live.files.")
            pending.append(path)
