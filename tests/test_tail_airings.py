"""The tail of a day that aired after its last emit must still be recorded.

Airings are written while a day is in the build horizon: each emit records what
has finished by then. The last emit before midnight leaves the rest of the
evening unrecorded and the next morning that day is no longer built, so the
walk's anchor (``last_episode_airings(before midnight)``) pointed at the last
*recorded* episode and the new day replayed the unrecorded tail. Reported as
"Home Movies is repeating": S04E07 played 22:17 on Dec 31 and 01:17 on Jan 1.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from nostalgia.catalog import Catalog
from nostalgia.paths import Paths
from nostalgia.pipeline import _catch_up_previous_day

JST = timezone(timedelta(hours=9))


def test_yesterdays_playout_tail_is_backfilled_before_the_anchor_is_read(
    catalog: Catalog, paths: Paths
) -> None:
    episodes = catalog.episodes()
    assert episodes
    episode = episodes[0]
    yesterday = date(2026, 12, 31)
    today = date(2027, 1, 1)

    start = datetime(2026, 12, 31, 22, 17, tzinfo=JST)
    finish = start + timedelta(minutes=11)
    document = {
        "items": [
            {
                "id": "20261231-0048-ep1",
                "start": start.isoformat(),
                "finish": finish.isoformat(),
                "source": {"source_type": "local", "path": episode.path},
            },
            # The second half of a split slot: not a separate airing.
            {
                "id": "20261231-0048-ep2",
                "start": finish.isoformat(),
                "finish": (finish + timedelta(minutes=3)).isoformat(),
                "source": {"source_type": "local", "path": episode.path},
            },
            # A spot is not an episode and the backfill must ignore it.
            {
                "id": "20261231-0048-a0000000-0",
                "start": start.isoformat(),
                "finish": finish.isoformat(),
                "source": {"source_type": "local", "path": "/app/media/commercials/x.mp4"},
            },
        ]
    }
    playout = paths.playout_dir / (
        "20261231T000000.000000000+0900_20270101T000000.000000000+0900.json"
    )
    playout.write_text(json.dumps(document), encoding="utf-8")

    now_ms = int((finish + timedelta(minutes=5)).timestamp() * 1000)
    recorded = _catch_up_previous_day(catalog, paths, today, now_ms=now_ms)

    assert recorded == 1
    day_start_ms = int(datetime(today.year, today.month, today.day, tzinfo=JST).timestamp() * 1000)
    anchor = catalog.last_episode_airings(before_ms=day_start_ms)
    assert anchor[episode.show_id][0] == episode.key


def test_backfill_leaves_an_unfinished_item_alone(
    catalog: Catalog, paths: Paths
) -> None:
    episodes = catalog.episodes()
    assert episodes
    episode = episodes[0]
    yesterday = date(2026, 12, 31)
    today = date(2027, 1, 1)

    start = datetime(2026, 12, 31, 23, 50, tzinfo=JST)
    finish = datetime(2027, 1, 1, 0, 1, tzinfo=JST)
    document = {
        "items": [
            {
                "id": "20261231-0049-ep1",
                "start": start.isoformat(),
                "finish": finish.isoformat(),
                "source": {"source_type": "local", "path": episode.path},
            }
        ]
    }
    playout = paths.playout_dir / (
        "20261231T000000.000000000+0900_20270101T000000.000000000+0900.json"
    )
    playout.write_text(json.dumps(document), encoding="utf-8")

    # "Now" is before the item's finish: it has not played yet.
    now_ms = int((start + timedelta(minutes=2)).timestamp() * 1000)
    assert _catch_up_previous_day(catalog, paths, today, now_ms=now_ms) == 0
