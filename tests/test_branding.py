from app.branding import signin_look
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
