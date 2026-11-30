#!/usr/bin/env python3
"""Check local navigation and assets after combining Docusaurus and MkDocs output."""

from __future__ import annotations

import argparse
from html.parser import HTMLParser
from pathlib import Path
from urllib.parse import unquote, urlsplit


class Links(HTMLParser):
    def __init__(self, text):
        super().__init__(convert_charrefs=True)
        self.targets = []
        self.ids = set()
        self.feed(text)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if values.get("id"):
            self.ids.add(values["id"])
        if tag == "a" and values.get("name"):
            self.ids.add(values["name"])
        for key in ("href", "src", "poster"):
            if values.get(key):
                self.targets.append(values[key])


def check(root, base_path="/OptPilot/", origin="https://minds-thu.github.io"):
    root = Path(root).resolve()
    pages = {path: Links(path.read_text(encoding="utf-8")) for path in root.rglob("*.html")}
    if not pages:
        return ["No built HTML pages found."]
    errors = []
    base = "/" + base_path.strip("/") if base_path.strip("/") else ""
    for source, document in list(pages.items()):
        for target in document.targets:
            url = urlsplit(target)
            if url.scheme or url.netloc:
                if (url.scheme + "://" + url.netloc).rstrip("/") != origin.rstrip("/"):
                    continue
            raw = unquote(url.path)
            if not raw:
                path = source
            elif raw.startswith("/"):
                if raw != base and not raw.startswith(base + "/"):
                    continue  # A different site on the same hosting origin.
                path = root / raw[len(base):].lstrip("/")
            else:
                path = source.parent / raw
            path = path.resolve()
            try:
                path.relative_to(root)
            except ValueError:
                errors.append(f"{source.relative_to(root)}: link leaves built site: {target}")
                continue
            if path.is_dir():
                path = path / "index.html"
            elif not path.exists() and not path.suffix:
                path = path.with_suffix(".html")
            if not path.is_file():
                errors.append(f"{source.relative_to(root)}: missing {target}")
            elif url.fragment and path.suffix == ".html":
                if path not in pages:
                    pages[path] = Links(path.read_text(encoding="utf-8"))
                if unquote(url.fragment) not in pages[path].ids:
                    errors.append(f"{source.relative_to(root)}: missing anchor {target}")
    return sorted(set(errors))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--base-path", default="/OptPilot/")
    args = parser.parse_args()
    errors = check(args.directory, args.base_path)
    if errors:
        print("\n".join(errors))
        return 1
    print("Combined website links, anchors and assets passed.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
