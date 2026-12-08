"""The Help page: the README, rendered as HTML.

The Docker image copies README.md into the package as data/guide.md (see the Dockerfile);
running from the source tree, the README itself is used. The README is ours and ships with
the code, so its HTML is trusted and passed through.
"""
import functools
import re
from pathlib import Path

import markdown

REPO = "https://github.com/dowouk/docker-manager"
_APP = Path(__file__).resolve().parent
_SOURCES = (_APP / "data" / "guide.md", _APP.parent / "README.md")

# The logo block and the "# Docker Manager" title: the dashboard has its own header.
_LOGO = re.compile(r"\A\s*<picture>.*?</picture>\s*", re.S)
_TITLE = re.compile(r"\A#\s[^\n]*\n")
# Links to files in the repo (examples/…) don't exist in the dashboard: send them to GitHub.
_REPO_LINK = re.compile(r'href="(?!#|[a-z][a-z0-9+.-]*:|/)([^"]+)"')


def slug(text: str, separator: str = "-") -> str:
    """The anchor GitHub gives a heading, so the README's own links work here too."""
    text = re.sub(r"<[^>]+>", "", text).strip().lower()
    text = re.sub(r"[^\w\- ]", "", text)
    return text.replace(" ", separator)


def render(text: str) -> str:
    text = _TITLE.sub("", _LOGO.sub("", text), count=1)
    html = markdown.markdown(
        text, extensions=["tables", "fenced_code", "toc"],
        extension_configs={"toc": {"slugify": slug}}, output_format="html")
    return _REPO_LINK.sub(lambda m: f'href="{REPO}/blob/main/{m.group(1)}"', html)


@functools.cache
def guide_html() -> str | None:
    """The rendered guide, or None if this install has no copy of it."""
    for path in _SOURCES:
        if path.is_file():
            return render(path.read_text(encoding="utf-8"))
    return None
