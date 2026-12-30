"""CivitAI descriptions are HTML written by strangers: keep simple formatting, links and CivitAI's own pictures."""

import re
from html import escape
from html.parser import HTMLParser
from urllib.parse import urlsplit

VOID = {"br", "hr", "img"}
TAGS = VOID | {"p", "h1", "h2", "h3", "h4", "h5", "h6", "strong", "b", "em", "i", "u", "s", "code", "pre",
               "blockquote", "ul", "ol", "li", "a", "span", "div", "table", "thead", "tbody", "tr", "td", "th"}
# Tags whose content is no text for the reader. Every other unknown tag is dropped, its text stays.
SILENT = {"script", "style", "template", "iframe", "object", "svg", "math", "noscript", "title", "textarea", "select"}
MAX_DEPTH = 100

_CIVITAI_HOST = re.compile(r"(?:[a-z0-9-]+\.)*civitai\.(?:com|red|green)", re.IGNORECASE | re.ASCII)
_LINK = re.compile(r"(?:https?://|mailto:)\S+", re.IGNORECASE)


def is_civitai_host(host):
    return bool(_CIVITAI_HOST.fullmatch(host or ""))


def sanitize_html(html, rewrite_img=None):
    """Allow-listed, always well-formed HTML.

    rewrite_img(src) -> the address to use for a picture, or None to drop it.
    Without it only https pictures on CivitAI hosts stay.
    """
    cleaner = _Cleaner(rewrite_img or _civitai_picture)
    cleaner.feed(html or "")
    cleaner.close()
    return cleaner.result()


def _civitai_picture(src):
    try:
        parts = urlsplit(src)
        return src if parts.scheme == "https" and is_civitai_host(parts.hostname) else None
    except ValueError:
        return None


class _Cleaner(HTMLParser):
    def __init__(self, picture):
        super().__init__(convert_charrefs=True)
        self._picture = picture
        self._out = []
        self._open = []
        self._silent = []  # open tags since the first silent one

    def result(self):
        return "".join(self._out) + "".join(f"</{tag}>" for tag in reversed(self._open))

    def handle_starttag(self, tag, attrs):
        if self._silent or tag in SILENT:
            if tag in SILENT:
                self._silent.append(tag)
            return
        if tag not in TAGS or len(self._open) >= MAX_DEPTH:
            return
        attrs = self._attributes(tag, dict(attrs))
        if attrs is None:
            return
        self._out.append(f"<{tag}" + "".join(f' {name}="{escape(value)}"' for name, value in attrs) + ">")
        if tag not in VOID:
            self._open.append(tag)

    def handle_startendtag(self, tag, attrs):
        # "<div/>" opens a div in HTML; "<svg/>" is complete.
        if tag not in SILENT:
            self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if self._silent:
            if tag in self._silent:
                del self._silent[len(self._silent) - 1 - self._silent[::-1].index(tag):]
        elif tag in self._open:
            while True:
                last = self._open.pop()
                self._out.append(f"</{last}>")
                if last == tag:
                    break

    def handle_data(self, data):
        if not self._silent:
            self._out.append(escape(data, quote=False))

    def _attributes(self, tag, attrs):
        """The attributes to write, or None when the tag is useless without its address."""
        if tag == "a":
            href = _address(attrs.get("href"))
            if _LINK.fullmatch(href):
                return [("href", href), ("target", "_blank"), ("rel", "noopener noreferrer nofollow")]
        if tag == "img":
            src = self._picture(_address(attrs.get("src")))
            if not src:
                return None
            sizes = [(name, attrs[name]) for name in ("width", "height")
                     if re.fullmatch(r"\d{1,5}", attrs.get(name) or "")]
            return [("src", src), ("alt", attrs.get("alt") or ""), *sizes]
        return []


def _address(value):
    # Browsers ignore control characters inside an address: "java\tscript:".
    return re.sub(r"[\x00-\x20\x7f]+", "", value or "")
