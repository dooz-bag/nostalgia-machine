"""Image-based corner bug support."""

from __future__ import annotations

from pathlib import Path

import pytest

from nostalgia.watermark import (
    WatermarkError,
    WatermarkLook,
    card_asset,
    image_asset,
    look_from_config,
)


def _png(path: Path) -> Path:
    # A 1x1 transparent PNG is enough: the card path only copies the file.
    path.write_bytes(
        bytes.fromhex(
            "89504e470d0a1a0a0000000d49484452000000010000000108060000001f15c4"
            "890000000d49444154789c6360000000020001e221bc330000000049454e44ae"
            "426082"
        )
    )
    return path


def test_image_asset_copies_the_logo(tmp_path: Path) -> None:
    logo = _png(tmp_path / "logo.png")
    look = WatermarkLook(image=str(logo))
    card = image_asset(look, cache_dir=tmp_path / "cache")
    assert card.is_file()
    assert card.read_bytes() == logo.read_bytes()


def test_card_asset_uses_the_image_when_set(tmp_path: Path) -> None:
    logo = _png(tmp_path / "logo.png")
    look = WatermarkLook(image=str(logo))
    card = card_asset(look, width=1280, height=720, cache_dir=tmp_path / "cache")
    assert card.read_bytes() == logo.read_bytes()


def test_missing_image_raises(tmp_path: Path) -> None:
    look = WatermarkLook(image=str(tmp_path / "missing.png"))
    with pytest.raises(WatermarkError):
        image_asset(look, cache_dir=tmp_path / "cache")


def test_look_from_config_carries_the_image() -> None:
    class _Config:
        text = "CARTOON NETWORK"
        image = "cn-logo.png"
        font = "Arial"
        font_size = 0.033
        colour = "white"
        opacity = 0.85
        uppercase = False
        margin_x_percent = 2.4
        margin_y_percent = 4.2
        width_percent = 8.0
        condense = 0.84

    look = look_from_config(_Config())
    assert look.image == "cn-logo.png"
