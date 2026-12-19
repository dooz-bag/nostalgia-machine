"""The channel's hard era window (1998-2010) bounds both ads and bumps."""

from __future__ import annotations

from nostalgia.assets import Asset
from nostalgia.bumps import BumpRequest, score_asset
from nostalgia.plan import era_ad_pool


def _ad(key: str, era: int | None) -> Asset:
    return Asset(
        key=f"ad:{key}",
        path=f"/media/commercials/{era or 'unknown'}/{key}.mp4",
        kind="ad",
        duration_ms=30_000,
        era_from=era,
        era_to=era,
    )


def _bump(key: str, era: int | None) -> Asset:
    return Asset(
        key=f"bump:{key}",
        path=f"/media/bumps/{key}.mkv",
        kind="bump",
        duration_ms=4_200,
        subject="athf",
        position="INTO",
        era_from=era,
        era_to=era,
    )


def test_ads_outside_the_window_are_never_eligible() -> None:
    pool = [_ad(f"a{index}", 2003) for index in range(20)] + [
        _ad("old", 1997),
        _ad("new", 2011),
    ]
    eligible, widened = era_ad_pool(pool, 2003, drift=10, era_from=1998, era_to=2010)
    assert not widened
    assert all(1998 <= asset.era_from <= 2010 for asset in eligible)


def test_widening_stays_inside_the_window() -> None:
    pool = [_ad("only", 2003)] + [_ad(f"b{index}", 1995) for index in range(30)]
    eligible, widened = era_ad_pool(pool, 2003, drift=0, era_from=1998, era_to=2010)
    assert widened
    assert all(asset.era_from is None or 1998 <= asset.era_from <= 2010 for asset in eligible)


def test_bumps_outside_the_window_are_rejected() -> None:
    request = BumpRequest(
        subject="this",
        position="INTO",
        this_show="athf",
        year=2003,
        era_from=1998,
        era_to=2010,
    )
    old, _ = score_asset(_bump("old", 1997), request, cool=False)
    new, _ = score_asset(_bump("new", 2011), request, cool=False)
    inside, _ = score_asset(_bump("inside", 2003), request, cool=False)
    assert old <= 0
    assert new <= 0
    assert inside > 0


def test_the_shipped_configs_use_the_1998_2010_window() -> None:
    from pathlib import Path

    from nostalgia.config import load_channels

    root = Path(__file__).resolve().parents[1]
    refs = load_channels(root / "config")
    for ref in refs:
        assert ref.config.ads.era_from == 1998
        assert ref.config.ads.era_to == 2010
        assert ref.config.bumps.era_from == 1998
        assert ref.config.bumps.era_to == 2010
