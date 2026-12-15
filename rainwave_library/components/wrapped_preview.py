import datetime as dt
import io
from contextlib import suppress
from itertools import groupby
from pathlib import Path

import httpx
from PIL import Image, ImageDraw, ImageFont, ImageOps

from rainwave_library.models.wrapped import SuggestionStats, Wrapped

from .wrapped import PREVIEW_SIZE, cover_dates, cover_totals

_WIDTH, _HEIGHT = PREVIEW_SIZE
_NAVY = "#182c3c"
_FONT = Path(__file__).with_name("Inter.ttf")


def _font(size: int, weight: int) -> ImageFont.FreeTypeFont:
    font = ImageFont.truetype(_FONT, size)
    font.set_variation_by_axes([min(size, 32), weight])
    return font


def _cover_background() -> Image.Image:
    # Match .wrapped-cover::before, drawing at double size for smooth rings.
    cover = Image.new("RGB", (_WIDTH, _HEIGHT), _NAVY)
    width = round(_WIDTH * 0.62)
    rings = Image.new("RGB", (width * 2, _HEIGHT * 2), _NAVY)
    draw = ImageDraw.Draw(rings)
    center = (rings.width, round(rings.height * 0.7))
    for radius in range(36, rings.width + rings.height, 36):
        draw.circle(center, radius, outline="#537181", width=4)
    rings = rings.resize((width, _HEIGHT), Image.Resampling.LANCZOS)
    fade = Image.linear_gradient("L").rotate(90).resize(rings.size)
    cover.paste(rings, (_WIDTH - width, 0), fade)
    return cover


def _avatar(url: str | None) -> Image.Image | None:
    if not url or not url.startswith("https://cdn.discordapp.com/"):
        return None
    try:
        response = httpx.get(f"{url.partition('?')[0]}?size=256", timeout=2)
        response.raise_for_status()
        with Image.open(io.BytesIO(response.content), formats=["PNG"]) as avatar:
            if max(avatar.size) <= 512:
                return avatar.convert("RGBA")
    except httpx.HTTPError, OSError, ValueError, Image.DecompressionBombError:
        pass
    return None


def _portrait(url: str | None, size: int) -> Image.Image:
    avatar = _avatar(url)
    if avatar is not None:
        frame = Image.new("RGBA", (size, size), _NAVY)
        frame.alpha_composite(ImageOps.fit(avatar, frame.size))
    else:
        # The page uses Bootstrap's person-circle when there is no Discord avatar.
        frame = Image.new("RGBA", (256, 256), _NAVY)
        draw = ImageDraw.Draw(frame)
        draw.circle((128, 128), 128, outline="white", width=15)
        draw.circle((128, 100), 47, fill="white")
        draw.ellipse((32, 164, 224, 292), fill="white")
    mask = Image.new("L", (512, 512))
    ImageDraw.Draw(mask).ellipse((0, 0, 511, 511), fill=255)
    frame.putalpha(mask.resize(frame.size, Image.Resampling.LANCZOS))
    return frame.resize((size, size), Image.Resampling.LANCZOS)


def _name_image(display_name: str, max_width: int) -> Image.Image:
    name = " ".join(display_name.split())
    primary = _font(40, 600)
    fonts = [primary]
    if not name.isascii():
        # Let installed fonts supply symbols and scripts missing from Inter.
        for filename in (
            "NotoEmoji-Regular.ttf",
            "seguisym.ttf",
            "DejaVuSans.ttf",
            "NotoSansCJK-Regular.ttc",
            "msyh.ttc",
            "YuGothM.ttc",
        ):
            with suppress(OSError):
                fonts.append(ImageFont.truetype(filename, 40))

    def font_for(char: str) -> ImageFont.FreeTypeFont:
        if not char.isascii():
            for font in fonts:
                # Compare against the font's missing glyph, using a noncharacter.
                missing = font.getmask("\uffff").getbbox()
                if font.getmask(char).getbbox() != missing:
                    return font
        return primary

    runs = [(font, "".join(chars)) for font, chars in groupby(name, font_for)]
    width = sum(font.getlength(text) for font, text in runs)
    layer = Image.new("RGBA", (int(width) + 6, 64))
    draw = ImageDraw.Draw(layer)
    x = 2.0
    for font, text in runs:
        draw.text((x, 46), text, font=font, fill="white", anchor="ls")
        x += font.getlength(text)
    layer.thumbnail((max_width, layer.height), Image.Resampling.LANCZOS)
    return layer


def wrapped_preview(
    through: dt.date,
    stats: Wrapped,
    suggestions: SuggestionStats,
    *,
    display_name: str,
    avatar_url: str | None,
) -> bytes:
    cover = _cover_background()
    draw = ImageDraw.Draw(cover)
    left = 64
    heading = _font(90, 750)
    title = "Rainwave Wrapped "
    draw.text((left, 152), title, font=heading, fill="white", anchor="ls")
    draw.text(
        (left + heading.getlength(title), 152),
        str(through.year),
        font=heading,
        fill="#ffa477",
        anchor="ls",
    )

    portrait = _portrait(avatar_url, 128)
    cover.paste(portrait, (left, 236), portrait)
    name_x = left + portrait.width + 28
    name = _name_image(display_name, _WIDTH - name_x - left)
    cover.paste(name, (name_x - 2, 278 - name.height // 2), name)
    draw.text(
        (name_x, 337),
        cover_dates(through),
        font=_font(26, 400),
        fill="white",
        anchor="ls",
    )

    totals = cover_totals(stats, suggestions)
    label_font = _font(24, 500)
    number_font = _font(56, 650)
    columns = [
        max(label_font.getlength(label), number_font.getlength(f"{count:,}"))
        for label, count in totals
    ]
    gap = (_WIDTH - left * 2 - sum(columns)) / (len(columns) - 1)
    x = float(left)
    for (label, count), width in zip(totals, columns, strict=True):
        draw.text((x, 467), label, font=label_font, fill="white", anchor="ls")
        draw.text((x, 539), f"{count:,}", font=number_font, fill="white", anchor="ls")
        x += width + gap

    output = io.BytesIO()
    cover.save(output, format="PNG")
    return output.getvalue()
