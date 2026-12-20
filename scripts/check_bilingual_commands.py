#!/usr/bin/env python3
"""Check copyable commands in the English and Chinese onboarding guides."""

from __future__ import annotations

import re
import sys
from pathlib import Path


WEBSITE = Path("website")
EN_DOCS = WEBSITE / "content/docs"
ZH_DOCS = WEBSITE / "i18n/zh-CN/docusaurus-plugin-content-docs/current"
PAIRS = (
    (Path("README.md"), Path("README.zh-CN.md")),
    (EN_DOCS / "start.mdx", ZH_DOCS / "start.mdx"),
    (EN_DOCS / "demo/index.mdx", ZH_DOCS / "demo/index.mdx"),
    (EN_DOCS / "interactive-evaluation.mdx", ZH_DOCS / "interactive-evaluation.mdx"),
)
SHELL_LANGUAGES = {"sh", "shell", "bash", "zsh", "bat", "cmd", "powershell", "pwsh"}
FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})\s*(.*)$")
# MDX guides can render a shared command by name instead of duplicating a fence.
COMMAND = re.compile(r"""^\s*<Command\s+name=(["'])([\w-]+)\1\s*/>\s*$""")


def command_blocks(path: Path) -> list[tuple[int, str, list[str]]]:
    blocks = []
    fence = ""
    for line_number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        match = FENCE.fullmatch(line)
        if not fence:
            # Both download guides render the same installer commands.
            if path.suffix == ".mdx" and re.fullmatch(r"\s*<Checksums\s*/>\s*", line):
                blocks.append((line_number, "Checksums", []))
                continue
            if path.suffix == ".mdx" and re.search(r"<Command\b", line):
                command = COMMAND.fullmatch(line)
                if not command:
                    raise ValueError(f"{path}:{line_number}: expected a named Command component")
                blocks.append((line_number, "Command", [command[2]]))
                continue
            if match is None:
                continue
            fence, info = match.groups()
            language = info.lower().split(maxsplit=1)[0] if info else ""
            start, body = line_number, []
        elif match and match[1].startswith(fence) and not match[2]:
            if language in SHELL_LANGUAGES:
                if not any(line.strip() for line in body):
                    raise ValueError(f"{path}:{start}: command block is empty")
                blocks.append((start, language, body))
            fence = ""
        elif language in SHELL_LANGUAGES:
            body.append(line)
    if fence:
        raise ValueError(f"{path}:{start}: code fence is not closed")
    if not blocks:
        raise ValueError(f"{path}: no command blocks found")
    return blocks


def main() -> int:
    root = Path(__file__).resolve().parents[1]
    failed = False
    for en_path, zh_path in PAIRS:
        try:
            english = command_blocks(root / en_path)
            chinese = command_blocks(root / zh_path)
        except (OSError, ValueError) as error:
            print(error, file=sys.stderr)
            failed = True
            continue
        if len(english) != len(chinese):
            print(
                f"{en_path} has {len(english)} command blocks; {zh_path} has {len(chinese)}.", file=sys.stderr
            )
            failed = True
        for (en_line, en_language, en_body), (zh_line, zh_language, zh_body) in zip(english, chinese):
            if (en_language, en_body) != (zh_language, zh_body):
                print(f"Command block differs: {en_path}:{en_line} and {zh_path}:{zh_line}.", file=sys.stderr)
                failed = True
    if failed:
        return 1
    print(f"English and Chinese commands match across {len(PAIRS)} onboarding guide pairs.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
