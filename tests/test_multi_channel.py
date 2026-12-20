"""Multi-channel registry, paths, lineup and telemetry."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from nostalgia.config import ConfigError, load_channels
from nostalgia.emit import EmitPaths, lineup_entry, lineup_json, write_lineup
from nostalgia.paths import Paths
from nostalgia.playback import ScheduleMap, write_schedule_map


def _write_channel(root: Path, name: str, number: str, tvg_id: str) -> Path:
    config = root / "config" / "channels" / name
    (config / "days").mkdir(parents=True, exist_ok=True)
    (config / "channel.yaml").write_text(
        f"""
channel:
  name: "{name}"
  number: "{number}"
  tvg_id: "{tvg_id}"
  grid:
    anchor: "2001-09-02"
    quantum_minutes: 15
    timezone: "America/New_York"
  horizon_days: 1
media_root: "media"
""".lstrip(),
        encoding="utf-8",
    )
    (config / "shows.yaml").write_text(
        """
shows:
  futurama:
    folder: shows/futurama
    family: sitcom
    slot: half
""".lstrip(),
        encoding="utf-8",
    )
    (config / "continuity.yaml").write_text(
        """
continuity:
  default-short:
    name: "Short"
    segments:
      - kind: episode
  default-half:
    name: "Half"
    segments:
      - kind: episode
  default-hour:
    name: "Hour"
    segments:
      - kind: episode
""".lstrip(),
        encoding="utf-8",
    )
    (config / "days" / "everyday.yaml").write_text(
        """
days:
  - name: everyday
    days: [mon, tue, wed, thu, fri, sat, sun]
    dayparts:
      - start: "00:00"
        end: "00:00"
        title: "All day"
        family: half
        shows: [futurama]
""".lstrip(),
        encoding="utf-8",
    )
    return config


def _write_root_channel(root: Path) -> None:
    config = root / "config"
    (config / "days").mkdir(parents=True, exist_ok=True)
    (config / "channel.yaml").write_text(
        """
channel:
  name: "Adult Swim"
  number: "1"
  tvg_id: "adultswim.1"
  grid:
    anchor: "2001-09-02"
    quantum_minutes: 15
    timezone: "America/New_York"
  horizon_days: 1
media_root: "media"
""".lstrip(),
        encoding="utf-8",
    )
    (config / "shows.yaml").write_text(
        """
shows:
  futurama:
    folder: shows/futurama
    family: sitcom
    slot: half
""".lstrip(),
        encoding="utf-8",
    )
    (config / "continuity.yaml").write_text(
        """
continuity:
  default-short:
    name: "Short"
    segments:
      - kind: episode
  default-half:
    name: "Half"
    segments:
      - kind: episode
  default-hour:
    name: "Hour"
    segments:
      - kind: episode
""".lstrip(),
        encoding="utf-8",
    )
    (config / "days" / "everyday.yaml").write_text(
        """
days:
  - name: everyday
    days: [mon, tue, wed, thu, fri, sat, sun]
    dayparts:
      - start: "00:00"
        end: "00:00"
        title: "All day"
        family: half
        shows: [futurama]
""".lstrip(),
        encoding="utf-8",
    )


def test_a_project_without_a_registry_is_one_channel(tmp_path: Path) -> None:
    _write_root_channel(tmp_path)
    refs = load_channels(tmp_path / "config")
    assert [ref.id for ref in refs] == ["adult-swim"]
    assert refs[0].config.channel.number == "1"


def test_the_registry_loads_every_channel(tmp_path: Path) -> None:
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    refs = load_channels(tmp_path / "config")
    assert [ref.id for ref in refs] == ["adult-swim", "cartoon-network"]
    assert [ref.config.channel.number for ref in refs] == ["1", "2"]


def test_duplicate_numbers_are_rejected(tmp_path: Path) -> None:
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "1", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(ConfigError):
        load_channels(tmp_path / "config")


def test_secondary_channel_paths_are_scoped(tmp_path: Path) -> None:
    root = Paths(tmp_path)
    cn = root.for_channel("cartoon-network")
    assert cn.config_dir == tmp_path / "config" / "channels" / "cartoon-network"
    assert cn.data_dir == tmp_path / "channels" / "cartoon-network" / "data"
    assert cn.playout_dir == tmp_path / "channels" / "cartoon-network" / "playout"
    assert cn.bumps_root == tmp_path / "media" / "channels" / "cartoon-network" / "bumps"
    assert cn.xmltv_dir == tmp_path / "xmltv"
    assert cn.ersatztv_dir == tmp_path / "lineup"


def test_lineup_lists_every_channel(tmp_path: Path) -> None:
    entries = [
        lineup_entry(
            channel_number="1",
            channel_name="Adult Swim",
            tvg_id="adultswim.1",
            channel_config_path="./channels/1/channel.json",
        ),
        lineup_entry(
            channel_number="2",
            channel_name="Cartoon Network",
            tvg_id="cartoonnetwork.2",
            channel_config_path="./channels/2/channel.json",
        ),
    ]
    path = write_lineup(
        channels=entries,
        output_folder="/app/hls",
        xmltv_folder="/app/xmltv",
        config_dir=tmp_path,
    )
    document = json.loads(path.read_text(encoding="utf-8"))
    assert [entry["number"] for entry in document["channels"]] == ["1", "2"]
    assert document["output"]["folder"] == "/app/hls"


def test_health_probes_only_the_root_channel_by_default(tmp_path: Path) -> None:
    """A secondary channel with no media yet must not make the stack unhealthy.

    ``health`` is the scheduler container's liveness probe, and the streamer
    waits on the scheduler being healthy. Iterating every channel here meant a
    freshly added channel with no playout blocked the whole deployment.
    """
    from nostalgia import cli

    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    paths = Paths(tmp_path)
    selected = cli._select_channels(paths, None, "health")
    assert [name for name, _config, _paths in selected] == ["adult-swim"]


def test_every_per_channel_command_iterates_the_registry(tmp_path: Path) -> None:
    """A second channel must not need a flag to be maintained.

    ``bumps``, ``conform``, ``lines`` and the rest used to target the root
    channel silently, so a two-channel project only ever rendered cards for one.
    """
    from nostalgia import cli

    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    paths = Paths(tmp_path)
    for command in ("bumps", "conform", "lines", "music", "tag", "import", "review", "autotag", "watermark", "shows"):
        selected = cli._select_channels(paths, None, command)
        assert [name for name, _config, _paths in selected] == [
            "adult-swim",
            "cartoon-network",
        ], command


def test_shared_defaults_apply_to_every_channel(tmp_path: Path) -> None:
    """The era window and encoding live once, in channels.yaml."""
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels.yaml").write_text(
        """
defaults:
  ads:
    era_from: 1998
    era_to: 2010
    era_drift_years: 10
  bumps:
    era_from: 1998
    era_to: 2010
    era_drift_years: 10
  encoding:
    width: 1280
    height: 720
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    refs = load_channels(tmp_path / "config")
    for ref in refs:
        assert ref.config.ads.era_from == 1998
        assert ref.config.ads.era_to == 2010
        assert ref.config.ads.era_drift_years == 10
        assert ref.config.bumps.era_drift_years == 10
        assert ref.config.encoding.width == 1280


def test_a_channel_can_override_a_shared_default(tmp_path: Path) -> None:
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels" / "cartoon-network" / "ads.yaml").write_text(
        "ads:\n  era_drift_years: 2\n", encoding="utf-8"
    )
    (tmp_path / "config" / "channels.yaml").write_text(
        """
defaults:
  ads:
    era_from: 1998
    era_to: 2010
    era_drift_years: 10
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    refs = {ref.id: ref for ref in load_channels(tmp_path / "config")}
    assert refs["adult-swim"].config.ads.era_drift_years == 10
    assert refs["cartoon-network"].config.ads.era_drift_years == 2
    # The inherited keys still apply where the channel said nothing.
    assert refs["cartoon-network"].config.ads.era_from == 1998


def test_a_secondary_channel_inherits_the_root_continuity(tmp_path: Path) -> None:
    """One break template for the project unless a channel overrides it."""
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "channels" / "cartoon-network" / "continuity.yaml").unlink()
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    refs = {ref.id: ref for ref in load_channels(tmp_path / "config")}
    assert set(refs["cartoon-network"].config.continuity) == set(
        refs["adult-swim"].config.continuity
    )


def test_alerts_are_project_wide(tmp_path: Path) -> None:
    """One bulletin interrupts every channel, so the settings are shared."""
    _write_root_channel(tmp_path)
    _write_channel(tmp_path, "cartoon-network", "2", "cartoonnetwork.2")
    (tmp_path / "config" / "alerts.yaml").write_text(
        "alerts:\n  enabled: true\n  duration_seconds: 44\n", encoding="utf-8"
    )
    (tmp_path / "config" / "channels.yaml").write_text(
        """
channels:
  - id: adult-swim
    config: "."
  - id: cartoon-network
    config: "channels/cartoon-network"
""".lstrip(),
        encoding="utf-8",
    )
    refs = {ref.id: ref for ref in load_channels(tmp_path / "config")}
    for ref in refs.values():
        assert ref.config.alerts.enabled is True
        assert ref.config.alerts.duration_seconds == 44


def test_alert_state_and_clips_are_shared(tmp_path: Path) -> None:
    root = Paths(tmp_path)
    cn = root.for_channel("cartoon-network")
    assert cn.alerts_state == root.alerts_state == tmp_path / "data" / "alerts.json"
    assert cn.alerts_root == root.alerts_root == tmp_path / "media" / "derived" / "alerts"


def test_schedule_map_merges_multiple_channels(tmp_path: Path) -> None:
    first = tmp_path / "one.json"
    second = tmp_path / "two.json"
    write_schedule_map(
        first,
        [
            {
                "channel": "1",
                "item_id": "a",
                "asset_key": "x",
                "kind": "episode",
                "start_ms": 0,
                "end_ms": 1000,
            }
        ],
    )
    write_schedule_map(
        second,
        [
            {
                "channel": "2",
                "item_id": "b",
                "asset_key": "y",
                "kind": "episode",
                "start_ms": 0,
                "end_ms": 1000,
            }
        ],
    )
    schedule = ScheduleMap([first, second])
    assert schedule.find("1", 500)["item_id"] == "a"
    assert schedule.find("2", 500)["item_id"] == "b"
    assert schedule.find("3", 500) is None
