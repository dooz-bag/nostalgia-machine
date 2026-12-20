"""Project path resolution.

Everything is derived from a single project root so the container, the native
Windows script and the tests all agree on where state lives. Overridable with
``NOSTALGIA_ROOT``.

A project can host more than one channel. The original channel (Adult Swim) keeps
the root layout -- ``config/``, ``data/``, ``playout/`` -- so every existing path
and test keeps working. Additional channels live under ``config/channels/<id>/``
and ``channels/<id>/``, with their own bumps, commercials, catalog and playout,
while sharing the show library, the ErsatzTV lineup and the XMLTV folder.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path


@dataclass(frozen=True, slots=True)
class Paths:
    root: Path
    channel: str | None = None
    """Channel id for a secondary channel; ``None`` is the root channel."""

    config_override: Path | None = None
    """Explicit config directory, used when a registry entry points elsewhere."""

    @classmethod
    def discover(cls, root: Path | str | None = None) -> "Paths":
        if root is not None:
            return cls(Path(root).resolve())
        env = os.environ.get("NOSTALGIA_ROOT")
        if env:
            return cls(Path(env).resolve())
        # src/nostalgia/paths.py -> project root
        return cls(Path(__file__).resolve().parents[2])

    def for_channel(self, channel: str | None, *, config_dir: Path | None = None) -> "Paths":
        """A view of the same project scoped to one channel."""
        if channel is None:
            return Paths(self.root)
        return Paths(self.root, channel=channel, config_override=config_dir)

    @property
    def is_root_channel(self) -> bool:
        return self.channel is None

    @property
    def root_config_dir(self) -> Path:
        """The project's top-level ``config/`` (where ``channels.yaml`` lives)."""
        return self.root / "config"

    @property
    def config_dir(self) -> Path:
        if self.config_override is not None:
            return Path(self.config_override)
        if self.channel is None:
            return self.root / "config"
        return self.root / "config" / "channels" / self.channel

    @property
    def data_dir(self) -> Path:
        if self.channel is None:
            return self.root / "data"
        return self.root / "channels" / self.channel / "data"

    @property
    def playout_dir(self) -> Path:
        if self.channel is None:
            return self.root / "playout"
        return self.root / "channels" / self.channel / "playout"

    @property
    def xmltv_dir(self) -> Path:
        """Shared guide folder: one ``{tvg_id}.xml`` per channel."""
        return self.root / "xmltv"

    @property
    def pending_xmltv_dir(self) -> Path:
        """Where a staged guide waits before launch.

        The root channel keeps the historical ``xmltv/pending`` location; a
        secondary channel stages under its own data folder so two channels can
        never overwrite each other's pending guide.
        """
        if self.channel is None:
            return self.xmltv_dir / "pending"
        return self.data_dir / "xmltv-pending"

    @property
    def ersatztv_dir(self) -> Path:
        """Where ``lineup.json`` and ``channels/<n>/channel.json`` live.

        A directory of its own, rather than the project root, so the streamer can be
        handed one read-only mount containing exactly the files it needs. Named
        ``lineup`` rather than ``ersatztv`` because the native Windows setup keeps
        the ErsatzTV binary in ``ersatztv/`` and the two must not collide.
        """
        return self.root / "lineup"

    @property
    def project_data_dir(self) -> Path:
        """Project-wide runtime state, shared by every channel."""
        return self.root / "data"

    @property
    def project_derived_root(self) -> Path:
        """Project-wide derived media (alerts), shared by every channel."""
        return self.media_root / "derived"

    @property
    def alerts_state(self) -> Path:
        """Pending/aired alert state. Project-wide: every channel airs the same bulletin."""
        return self.project_data_dir / "alerts.json"

    @property
    def alerts_root(self) -> Path:
        """Rendered alert clips. Project-wide, under the shared media tree."""
        return self.project_derived_root / "alerts"

    @property
    def catalog(self) -> Path:
        return self.data_dir / "catalog.sqlite"

    @property
    def skips(self) -> Path:
        """Pending "skip this programme" overrides.

        Runtime state, not configuration: it is a record of what was clicked and it
        is meant to age out. Under ``data/`` so it is never committed.
        """
        return self.data_dir / "skips.json"

    @property
    def media_root(self) -> Path:
        """The shared media tree: shows, imports and every channel's pools."""
        return self.root / "media"

    @property
    def channel_media_root(self) -> Path:
        """Where this channel's bumps, commercials and derived files live."""
        if self.channel is None:
            return self.media_root
        return self.media_root / "channels" / self.channel

    @property
    def bumps_root(self) -> Path:
        return self.channel_media_root / "bumps"

    @property
    def commercials_root(self) -> Path:
        return self.channel_media_root / "commercials"

    @property
    def idents_root(self) -> Path:
        return self.channel_media_root / "idents"

    @property
    def extras_root(self) -> Path:
        return self.channel_media_root / "extras"

    @property
    def music_root(self) -> Path:
        return self.channel_media_root / "music"

    @property
    def derived_root(self) -> Path:
        return self.channel_media_root / "derived"

    @property
    def watermark_root(self) -> Path:
        return self.derived_root / "watermark"

    @property
    def conformed_root(self) -> Path:
        return self.derived_root / "conformed"

    @property
    def breaks_root(self) -> Path:
        return self.derived_root / "breaks"

    @property
    def generated_bumps_root(self) -> Path:
        return self.bumps_root / "generated"

    @property
    def imports_root(self) -> Path:
        return self.media_root / "imports"

    def saw(self, path: Path) -> Path:
        """Translate a host path into the path the *streamer* should be told about.

        Inside Docker the mounts do not mirror the repo (``./playout`` becomes
        ``/app/playout`` and the media mount can point anywhere), so writing host
        paths into ``lineup.json`` produces a config that only works on the host.
        Set ``NOSTALGIA_CONTAINER_ROOT=/app`` to remap; unset, this is identity.
        """
        target = os.environ.get("NOSTALGIA_CONTAINER_ROOT")
        if not target:
            return path
        path, root = Path(path).resolve(), self.root.resolve()
        try:
            relative = path.relative_to(root)
        except ValueError:
            return path
        return Path(target) / relative

    def media_for_streamer(self) -> Path:
        """The media root as the streamer sees it."""
        override = os.environ.get("NOSTALGIA_MEDIA_ROOT")
        return Path(override) if override else self.saw(self.media_root)

    def media(self, *parts: str) -> Path:
        return self.media_root.joinpath(*parts)

    def ensure_runtime_dirs(self) -> None:
        for path in (
            self.data_dir,
            self.playout_dir,
            self.xmltv_dir,
            self.ersatztv_dir,
        ):
            path.mkdir(parents=True, exist_ok=True)


__all__ = ["Paths"]
