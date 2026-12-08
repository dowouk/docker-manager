"""The sign-in page's branding: turns the saved settings into the look the template draws, and
keeps the uploaded logo and favicon (files in {data_dir}/branding/, served from the dashboard's
own origin, so every upload is checked before it is written)."""
import hashlib
import logging
import os
import re
import struct
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass

from app.config import SIGNIN_COLOUR_DEFAULTS, Settings

log = logging.getLogger(__name__)

_HEX = re.compile(r"#[0-9a-fA-F]{6}")


def _colour(value: str | None, name: str) -> str:
    """A stored colour if it is a plain #rrggbb value, else the default – never trust the stored text."""
    if isinstance(value, str) and _HEX.fullmatch(value):
        return value.lower()
    return SIGNIN_COLOUR_DEFAULTS[name]


def _rgba(hex_colour: str, alpha: float) -> str:
    r, g, b = (int(hex_colour[i:i + 2], 16) for i in (1, 3, 5))
    return f"rgba({r},{g},{b},{f'{alpha:g}'.lstrip('0')})"


def signin_look(settings: Settings) -> dict:
    """The style attribute, headline, tagline lines and footer for the sign-in page."""
    bg = _colour(settings.signin_bg, "signin_bg")
    c1 = _colour(settings.signin_colour_1, "signin_colour_1")
    c3 = _colour(settings.signin_colour_3, "signin_colour_3")
    stops = [c1]
    if settings.signin_colour_2:
        at = min(100, max(0, int(settings.signin_colour_2_at)))
        stops.append(f"{_colour(settings.signin_colour_2, 'signin_colour_2')} {at}%")
    stops.append(c3)
    style = (f"--si-bg:{bg};--si-glow-1:{_rgba(c1, .45)};--si-glow-3:{_rgba(c3, .4)};"
             f"--si-grad:linear-gradient(90deg,{','.join(stops)});--si-accent:{c1}")
    return {
        "style": style,
        "headline": (settings.signin_headline_1, settings.signin_headline_2),
        "tagline": list(settings.signin_tagline),
        "footer": (settings.signin_footer or "").strip() or None,
    }


def accent_style(settings: Settings) -> str:
    """CSS custom properties for the dashboard's main button colour, from validated #rrggbb values only."""
    accent = _colour(settings.accent, "accent")
    on_accent = _colour(settings.on_accent, "on_accent")
    r, g, b = (int(accent[i:i + 2], 16) for i in (1, 3, 5))
    hover = "#" + "".join(f"{round(c * 0.88):02x}" for c in (r, g, b))  # 12% darker
    return (f"--accent:{accent};--accent-hover:{hover};--on-accent:{on_accent};"
            f"--accent-ring:{_rgba(accent, .45)};--accent-tint:{_rgba(accent, .16)}")


# --- logo and favicon uploads ---------------------------------------------------------------

MEDIA_TYPES = {"png": "image/png", "jpeg": "image/jpeg", "webp": "image/webp",
               "ico": "image/x-icon", "svg": "image/svg+xml"}
_TYPE_LABELS = {"png": "PNG", "jpeg": "JPEG", "webp": "WebP", "ico": "ICO", "svg": "SVG"}
_BAD_SVG = "That SVG can't be used"
# A DTD can declare entities (billion laughs, external files), so it is refused before parsing.
_SVG_DECLARATION = re.compile(r"<!\s*(?:doctype|entity)", re.IGNORECASE)
_SVG_SCRIPT = re.compile(r"<\s*(?:[\w.-]+:)?script", re.IGNORECASE)
_SVG_EVENT = re.compile(r"[\s\"'/:]on[a-z-]*\s*=", re.IGNORECASE)


class UploadRejected(ValueError):
    """An upload that can't be used; the message is shown to the Admin as it is."""


@dataclass(frozen=True)
class Asset:
    name: str
    max_bytes: int
    types: tuple[str, ...]
    square_png: bool = False

    def wrong_type(self) -> str:
        labels = [_TYPE_LABELS[t] for t in self.types]
        return f"Use a {', '.join(labels[:-1])} or {labels[-1]} file"


LOGO = Asset("logo", max_bytes=512 * 1024, types=("png", "jpeg", "webp", "svg"))
FAVICON = Asset("favicon", max_bytes=256 * 1024, types=("png", "ico", "svg"), square_png=True)


def _svg_text(data: bytes) -> str | None:
    """The document as text if it looks like an SVG (UTF-8 only), else None."""
    try:
        text = data.removeprefix(b"\xef\xbb\xbf").decode("utf-8")
    except UnicodeDecodeError:
        return None
    text = text.lstrip()
    return text if text.startswith(("<?xml", "<svg")) or re.match(r"<[\w.-]+:svg\b", text) else None


_SVG_ROOT = "{http://www.w3.org/2000/svg}svg"


def _local(name: str) -> str:
    return name.rsplit("}", 1)[-1].rsplit(":", 1)[-1].lower()


def _parse_svg(text: str) -> ET.Element | None:
    """The root element if the text is a well-formed SVG; only ever called without a DTD."""
    try:
        root = ET.fromstring(text)
    except ET.ParseError:
        return None
    return root if _local(root.tag) == "svg" else None


def sniff(data: bytes) -> str | None:
    """What the file really is, from its bytes: png, jpeg, webp, ico, svg or None."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "png"
    if data.startswith(b"\xff\xd8\xff"):
        return "jpeg"
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return "webp"
    if data.startswith(b"\x00\x00\x01\x00"):
        return "ico"
    text = _svg_text(data)
    if text is None:
        return None
    if _SVG_DECLARATION.search(text):
        return "svg"  # never parsed; save_asset refuses it as an SVG that can't be used
    return "svg" if _parse_svg(text) is not None else None


def _svg_is_safe(data: bytes) -> bool:
    text = _svg_text(data)
    if text is None or _SVG_DECLARATION.search(text) or _SVG_SCRIPT.search(text) \
            or _SVG_EVENT.search(text):
        return False
    root = _parse_svg(text)
    if root is None or root.tag != _SVG_ROOT:  # without the SVG namespace <img> won't draw it
        return False
    for el in root.iter():
        if _local(el.tag) == "script" or any(_local(a).startswith("on") for a in el.attrib):
            return False
    return True


def _png_is_square(data: bytes) -> bool:
    if len(data) < 24 or data[12:16] != b"IHDR":
        return False
    width, height = struct.unpack(">II", data[16:24])
    return width > 0 and width == height


def _folder(data_dir: str) -> str:
    return os.path.join(data_dir, "branding")


def save_asset(data_dir: str, asset: Asset, data: bytes) -> None:
    """Check the upload and, only if it can be used, replace the asset's file with it."""
    if not data:
        raise UploadRejected("Choose a file")
    if len(data) > asset.max_bytes:
        raise UploadRejected(f"That file is too big - the limit is {asset.max_bytes // 1024} KB")
    kind = sniff(data)
    if kind not in asset.types:
        raise UploadRejected(asset.wrong_type())
    if kind == "svg" and not _svg_is_safe(data):
        raise UploadRejected(_BAD_SVG)
    if kind == "png" and asset.square_png and not _png_is_square(data):
        raise UploadRejected("Use a square image")
    folder = _folder(data_dir)
    os.makedirs(folder, exist_ok=True)
    # The temp name never matches {name}.{type}, so a half-written file is never served.
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=f".{asset.name}-", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, os.path.join(folder, f"{asset.name}.{kind}"))
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    _remove(folder, asset, keep=kind)


def _remove(folder: str, asset: Asset, keep: str | None = None) -> None:
    for kind in asset.types:
        if kind != keep:
            try:
                os.unlink(os.path.join(folder, f"{asset.name}.{kind}"))
            except FileNotFoundError:
                pass


def remove_asset(data_dir: str, asset: Asset) -> None:
    _remove(_folder(data_dir), asset)


def current_asset(data_dir: str, asset: Asset) -> tuple[str, str, bytes] | None:
    """(media type, version, bytes) of the uploaded file, or None – never an error."""
    for kind in asset.types:
        path = os.path.join(_folder(data_dir), f"{asset.name}.{kind}")
        try:
            with open(path, "rb") as f:
                data = f.read(asset.max_bytes + 1)
        except FileNotFoundError:
            continue
        except OSError:
            log.warning("Couldn't read the uploaded %s", asset.name, exc_info=True)
            return None
        if not data or len(data) > asset.max_bytes:  # emptied or swapped by hand: ignore it
            return None
        return MEDIA_TYPES[kind], hashlib.sha256(data).hexdigest()[:12], data
    return None


def asset_url(data_dir: str, asset: Asset) -> str | None:
    """The asset's address with its version, so a new upload is a new URL; None with no upload."""
    found = current_asset(data_dir, asset)
    return f"/branding/{asset.name}?v={found[1]}" if found else None


def branding_logo(data_dir: str) -> str | None:
    return asset_url(data_dir, LOGO)


DEFAULT_FAVICON_LINKS = (
    {"rel": "icon", "href": "/static/favicon.ico", "type": None, "sizes": "16x16 32x32 48x48"},
    {"rel": "icon", "href": "/static/icon-512.png", "type": "image/png", "sizes": "512x512"},
    {"rel": "apple-touch-icon", "href": "/static/icon-180.png", "type": None, "sizes": None},
)


def favicon_links(data_dir: str) -> list[dict]:
    """The <link> tags for the browser tab icon: the uploaded favicon, or DOWO's defaults."""
    found = current_asset(data_dir, FAVICON)
    if found is None:
        return [dict(link) for link in DEFAULT_FAVICON_LINKS]
    media_type, version, _ = found
    href = f"/branding/favicon?v={version}"
    links = [{"rel": "icon", "href": href, "type": media_type, "sizes": None}]
    if media_type == "image/png":
        links.append({"rel": "apple-touch-icon", "href": href, "type": None, "sizes": None})
    return links
