import os
import struct

import pytest

from app.branding import (
    FAVICON, LOGO, UploadRejected, current_asset, remove_asset, save_asset, signin_look, sniff,
)
from app.config import Settings


def test_defaults():
    style = signin_look(Settings(_env_file=None))["style"]
    assert "--si-bg:#0b1220" in style
    assert "rgba(36,150,237,.45)" in style
    assert "rgba(45,212,191,.4)" in style
    assert "linear-gradient(90deg,#2496ed,#38bdf8 50%,#2dd4bf)" in style
    assert "--si-accent:#2496ed" in style


def test_three_stops_at_position():
    s = Settings(_env_file=None, signin_colour_1="#5a3fe8", signin_colour_2="#e0338a",
                 signin_colour_2_at=45, signin_colour_3="#ff7a3d")
    assert "linear-gradient(90deg,#5a3fe8,#e0338a 45%,#ff7a3d)" in signin_look(s)["style"]


def test_two_stops_without_middle():
    style = signin_look(Settings(_env_file=None, signin_colour_2=None))["style"]
    assert "linear-gradient(90deg,#2496ed,#2dd4bf)" in style


def test_bad_stored_colour_falls_back():
    style = signin_look(Settings(_env_file=None, signin_bg="red;x"))["style"]
    assert "--si-bg:#0b1220" in style
    assert "red" not in style


def test_text_comes_through():
    look = signin_look(Settings(_env_file=None))
    assert look["headline"] == ("Every container.", "Always up to date.")
    assert len(look["tagline"]) == 2
    assert look["footer"] == "DOWO Docker Manager"


def test_blank_footer_is_none():
    assert signin_look(Settings(_env_file=None, signin_footer=""))["footer"] is None
    assert signin_look(Settings(_env_file=None, signin_footer="  "))["footer"] is None


# --- logo and favicon uploads ----------------------------------------------------------


def png(width=32, height=32, pad=40):
    return (b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR" + struct.pack(">II", width, height)
            + b"\x08\x06\x00\x00\x00" + b"\x00" * pad)


JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 40
WEBP = b"RIFF\x24\x00\x00\x00WEBPVP8 " + b"\x00" * 40
ICO = b"\x00\x00\x01\x00\x01\x00" + b"\x00" * 40
SVG = b'<svg xmlns="http://www.w3.org/2000/svg" width="10" height="10"><rect width="10" height="10"/></svg>'


def test_sniff_recognises_each_type():
    assert sniff(png()) == "png"
    assert sniff(JPEG) == "jpeg"
    assert sniff(WEBP) == "webp"
    assert sniff(ICO) == "ico"
    assert sniff(SVG) == "svg"
    assert sniff(b'\xef\xbb\xbf  \n<?xml version="1.0"?>\n' + SVG) == "svg"


def test_sniff_refuses_other_things():
    assert sniff(b"GIF89a" + b"\x00" * 20) is None
    assert sniff(b"<html><body>hi</body></html>") is None
    assert sniff(b"<svg") is None  # not well formed
    assert sniff(b'<?xml version="1.0"?><html/>') is None  # root isn't svg
    assert sniff(b"RIFF") is None
    assert sniff(b"") is None


def test_save_and_read_back(tmp_path):
    save_asset(str(tmp_path), LOGO, png(200, 50))
    media, version, data = current_asset(str(tmp_path), LOGO)
    assert media == "image/png" and data == png(200, 50) and len(version) == 12
    assert os.listdir(tmp_path / "branding") == ["logo.png"]


@pytest.mark.parametrize("asset, data, message", [
    (LOGO, b"", "Choose a file"),
    (LOGO, png(pad=512 * 1024), "That file is too big - the limit is 512 KB"),
    (FAVICON, png(pad=256 * 1024), "That file is too big - the limit is 256 KB"),
    (LOGO, ICO, "Use a PNG, JPEG, WebP or SVG file"),
    (FAVICON, JPEG, "Use a PNG, ICO or SVG file"),
    (LOGO, b"just text", "Use a PNG, JPEG, WebP or SVG file"),
    (LOGO, b'<?xml version="1.0"?><!DOCTYPE svg [<!ENTITY x "y">]><svg xmlns="http://www.w3.org/2000/svg">&x;</svg>',
     "That SVG can't be used"),
    (LOGO, b'<svg xmlns="http://www.w3.org/2000/svg"><!entity x "y"></svg>', "That SVG can't be used"),
    (LOGO, b'<svg xmlns="http://www.w3.org/2000/svg"><!doctype x></svg>', "That SVG can't be used"),
    (LOGO, b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>', "That SVG can't be used"),
    (LOGO, b'<svg width="10" height="10"><rect width="10" height="10"/></svg>', "That SVG can't be used"),
    (LOGO, b'<svg xmlns="http://example.com/other"><rect/></svg>', "That SVG can't be used"),
    (LOGO, b'<svg xmlns="http://www.w3.org/2000/svg"><SCRIPT>alert(1)</SCRIPT></svg>', "That SVG can't be used"),
    (LOGO, b'<s:svg xmlns:s="http://www.w3.org/2000/svg"><s:script>alert(1)</s:script></s:svg>',
     "That SVG can't be used"),
    (FAVICON, b'<svg xmlns="http://www.w3.org/2000/svg" onload="alert(1)"/>', "That SVG can't be used"),
    (FAVICON, b'<svg xmlns="http://www.w3.org/2000/svg"><a\nonclick ="x()"/></svg>', "That SVG can't be used"),
    (FAVICON, png(32, 16), "Use a square image"),
    (FAVICON, b"\x89PNG\r\n\x1a\n\x00", "Use a square image"),  # too short to have a size
])
def test_save_rejects(tmp_path, asset, data, message):
    with pytest.raises(UploadRejected) as exc:
        save_asset(str(tmp_path), asset, data)
    assert str(exc.value) == message


def test_non_square_png_is_fine_as_a_logo(tmp_path):
    save_asset(str(tmp_path), LOGO, png(300, 60))
    assert current_asset(str(tmp_path), LOGO)[0] == "image/png"


def test_rejected_upload_leaves_previous_file(tmp_path):
    save_asset(str(tmp_path), FAVICON, png())
    before = current_asset(str(tmp_path), FAVICON)
    for bad in (b"", ICO[:2], png(32, 16), b'<svg xmlns="http://www.w3.org/2000/svg"><script/></svg>'):
        with pytest.raises(UploadRejected):
            save_asset(str(tmp_path), FAVICON, bad)
    assert current_asset(str(tmp_path), FAVICON) == before
    assert os.listdir(tmp_path / "branding") == ["favicon.png"]


def test_replacing_png_with_svg_leaves_only_svg(tmp_path):
    save_asset(str(tmp_path), LOGO, png())
    save_asset(str(tmp_path), LOGO, SVG)
    assert os.listdir(tmp_path / "branding") == ["logo.svg"]
    assert current_asset(str(tmp_path), LOGO)[0] == "image/svg+xml"


def test_logo_and_favicon_are_separate(tmp_path):
    save_asset(str(tmp_path), LOGO, png())
    save_asset(str(tmp_path), FAVICON, ICO)
    assert sorted(os.listdir(tmp_path / "branding")) == ["favicon.ico", "logo.png"]
    remove_asset(str(tmp_path), LOGO)
    assert current_asset(str(tmp_path), LOGO) is None
    assert current_asset(str(tmp_path), FAVICON)[0] == "image/x-icon"


def test_current_asset_none_when_missing(tmp_path):
    assert current_asset(str(tmp_path), LOGO) is None  # no branding folder at all
    remove_asset(str(tmp_path), LOGO)  # nothing to remove is fine
    save_asset(str(tmp_path), LOGO, png())
    os.remove(tmp_path / "branding" / "logo.png")  # deleted by hand
    assert current_asset(str(tmp_path), LOGO) is None


def test_version_changes_with_content(tmp_path):
    save_asset(str(tmp_path), LOGO, png(10, 10))
    first = current_asset(str(tmp_path), LOGO)[1]
    save_asset(str(tmp_path), LOGO, png(20, 20))
    assert current_asset(str(tmp_path), LOGO)[1] != first


def test_accent_defaults_to_dowo_purple_with_white_text():
    from app.branding import accent_style
    style = accent_style(Settings(_env_file=None))
    assert "--accent:#b04ad8;" in style and "--on-accent:#ffffff;" in style
    assert "--accent-hover:#9b41be;" in style  # 12% darker
    assert "--accent-ring:rgba(176,74,216,.45);" in style and "--accent-tint:rgba(176,74,216,.16)" in style


def test_accent_uses_saved_colours_and_ignores_bad_ones():
    from app.branding import accent_style
    style = accent_style(Settings(_env_file=None, accent="#2563EB", on_accent="#000000"))
    assert "--accent:#2563eb;" in style and "--on-accent:#000000;" in style
    bad = accent_style(Settings(_env_file=None, accent="red;x", on_accent="url(x)"))
    assert "--accent:#b04ad8;" in bad and "--on-accent:#ffffff;" in bad and "red" not in bad
