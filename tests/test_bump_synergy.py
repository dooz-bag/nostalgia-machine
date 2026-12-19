"""Show-specific synergy: exact cards beat family, promo and neutral cards."""

from __future__ import annotations

from nostalgia.assets import NEUTRAL, Asset
from nostalgia.bumps import BumpRequest, choose, rank


def _bump(key: str, subject: str | None, position: str | None = None, *, family: str | None = None) -> Asset:
    return Asset(
        key=key,
        path=f"/media/bumps/{key}.mkv",
        kind="bump",
        duration_ms=4_200,
        subject=subject,
        position=position,
        era_from=2003,
        era_to=2003,
        family=family,
    )


def _request(**kwargs) -> BumpRequest:
    return BumpRequest(
        subject="this",
        position="INTO",
        this_show="ed-edd-n-eddy",
        next_show="dexters-laboratory",
        year=2003,
        family="cartoon",
        **kwargs,
    )


def test_exact_card_beats_family_and_neutral() -> None:
    pool = [
        _bump("exact", "ed-edd-n-eddy", "INTO", family="cartoon"),
        _bump("family", "dexters-laboratory", "INTO", family="cartoon"),
        _bump("neutral", NEUTRAL, "ANY"),
    ]
    ranked = rank(pool, _request())
    assert ranked[0].asset.key == "exact"
    assert ranked[0].tier == "exact"


def test_allow_family_false_makes_family_ineligible() -> None:
    pool = [
        _bump("family", "dexters-laboratory", "INTO", family="cartoon"),
        _bump("neutral", NEUTRAL, "ANY"),
    ]
    request = _request(allow_family=False, allow_other_shows=False)
    ranked = rank(pool, request)
    assert [item.asset.key for item in ranked] == ["neutral"]


def test_allow_other_shows_false_makes_promos_ineligible() -> None:
    pool = [
        _bump("promo", "johnny-bravo", None, family="cartoon"),
        _bump("neutral", NEUTRAL, "ANY"),
    ]
    request = _request(allow_other_shows=False, allow_family=False)
    ranked = rank(pool, request)
    assert [item.asset.key for item in ranked] == ["neutral"]


def test_promo_share_zero_never_picks_a_general_card() -> None:
    pool = [
        _bump("exact", "ed-edd-n-eddy", "INTO", family="cartoon"),
        _bump("neutral", NEUTRAL, "ANY"),
    ]
    choice = choose(pool, _request(), min_score=6.0, promo_share=0.0)
    assert choice.asset.key == "exact"
    assert not choice.fallback


def test_allow_family_true_preserves_the_old_behaviour() -> None:
    pool = [
        _bump("family", "dexters-laboratory", "INTO", family="cartoon"),
        _bump("neutral", NEUTRAL, "ANY"),
    ]
    request = _request(allow_family=True, allow_other_shows=True)
    ranked = rank(pool, request)
    assert ranked[0].asset.key == "family"
    assert ranked[0].tier == "family"
