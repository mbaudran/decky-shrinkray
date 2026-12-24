"""Steam's text format: names in quotes, each with a text or a { } block.

    "AppState"
    {
        "appid"    "480"
        "UserConfig" { "language" "english" }
    }
"""

import re
from pathlib import Path

LARGEST = 1 << 20  # a library with 10,000 games has a list of some 250 KB
# re needs much memory for each turn of a ( )*. So it only turns at a backslash,
# not at every character.
TOKEN = re.compile(r'\s*(?:"([^"\\]*(?:\\.[^"\\]*)*)"|([{}]))', re.DOTALL)
ESCAPED = re.compile(r"\\(.)", re.DOTALL)
SPECIAL = {"n": "\n", "t": "\t"}


class BadVdf(ValueError):
    """The text is damaged or cut off."""


def read_vdf(path: Path) -> dict:
    """parse_vdf for a file. Bytes that are not UTF-8 are kept as os.fsdecode does."""
    with open(path, "rb") as file:
        data = file.read(LARGEST + 1)
    if len(data) > LARGEST:
        raise BadVdf("the file is too large")
    return parse_vdf(data.decode("utf-8", "surrogateescape"))


def parse_vdf(text: str) -> dict:
    """The text as nested dicts. Names are in lower case: Steam ignores case there."""
    root = {}
    open_blocks = [root]
    name = None
    end = len(text.rstrip())
    at = 0
    while at < end:
        match = TOKEN.match(text, at)
        if match is None:
            raise BadVdf(f"something unknown at character {at}")
        at = match.end()
        string, brace = match.groups()
        if brace == "{" and name is not None:
            block = open_blocks[-1][name] = {}
            open_blocks.append(block)
            name = None
        elif brace == "}" and name is None and len(open_blocks) > 1:
            open_blocks.pop()
        elif brace:
            raise BadVdf(f"unexpected {brace} at character {at}")
        else:
            string = ESCAPED.sub(lambda m: SPECIAL.get(m[1], m[1]), string)
            if name is None:
                name = string.lower()
            else:
                open_blocks[-1][name] = string
                name = None
    if name is not None or len(open_blocks) > 1:
        raise BadVdf("the text is cut off")
    return root
