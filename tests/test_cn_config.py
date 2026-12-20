"""The Cartoon Network channel config loads and is internally consistent."""

from __future__ import annotations

from pathlib import Path

import yaml

from nostalgia.bumpgen import load_era_packs
from nostalgia.bumplines import check_line
from nostalgia.config import load_channels


def _cn():
    root = Path(__file__).resolve().parents[1]
    refs = load_channels(root / "config")
    return next(ref for ref in refs if ref.id == "cartoon-network")


def test_cn_channel_loads() -> None:
    ref = _cn()
    assert ref.config.channel.name == "Cartoon Network"
    assert ref.config.channel.number == "2"
    assert ref.config.channel.tvg_id == "cartoonnetwork.2"
    assert ref.config.era_year == 2002
    # Resolved against the channel's config dir, so the image is found wherever
    # the process happens to be running from.
    assert Path(ref.config.watermark.image).name == "cn-logo.png"
    assert Path(ref.config.watermark.image).is_file()


def test_cn_shows_include_the_core_five() -> None:
    ref = _cn()
    for show_id in (
        "ed-edd-n-eddy",
        "the-powerpuff-girls",
        "courage-the-cowardly-dog",
        "dexters-laboratory",
        "codename-kids-next-door",
    ):
        assert show_id in ref.config.shows


def test_cn_is_show_specific() -> None:
    ref = _cn()
    assert ref.config.bumps.strictness == "strict"
    assert ref.config.bumps.allow_other_shows is False
    assert ref.config.bumps.allow_family is False
    assert ref.config.bumps.promo_share == 0.0


def test_cn_style_packs_cover_the_window() -> None:
    root = Path(__file__).resolve().parents[1]
    packs = load_era_packs(root / "config" / "channels" / "cartoon-network" / "bumps-era.yaml")
    assert {"1998", "2000", "2002", "2004", "2006", "2008", "2010"} <= set(packs.styles)
    assert packs.brand_for("2002") == "CARTOON NETWORK"


def test_cn_bump_lines_pass_the_truth_guard() -> None:
    root = Path(__file__).resolve().parents[1]
    lines = yaml.safe_load(
        (root / "config" / "channels" / "cartoon-network" / "bump-lines.yaml").read_text(
            encoding="utf-8"
        )
    )["lines"]
    for position, entries in lines.items():
        for line in entries:
            assert check_line(position, line) == [], (position, line)
