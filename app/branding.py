"""The sign-in page's branding: turns the saved settings into the look the template draws."""
import re

from app.config import SIGNIN_COLOUR_DEFAULTS, Settings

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
