# Setup

## Prerequisites

| Need | Why | Notes |
|---|---|---|
| Python 3.12+ | the scheduler | only stdlib beyond 4 small packages |
| ffmpeg + ffprobe | durations, bump rendering | Docker images install it |
| ~2 GB free | catalog + generated cards | plus your media |
| yt-dlp *or* the `ia` CLI (optional) | bulk-downloading commercials | `scripts/import-breaks.ps1` needs neither — it uses plain HTTP |
| Docker (optional) | the compose deployment | |

On Windows:

```powershell
winget install Gyan.FFmpeg
.\run.ps1 setup
```

> **Do not** put `config/`, `playout/` or `data/` inside a OneDrive-synced folder.
> (Regenerated on every `emit`, so sync clients will thrash on them.)
> ErsatzTV Next writes video segments continuously while a channel plays, and
> OneDrive will corrupt that. `C:\Projects\...` is fine; `Documents` usually is not.

## 1. Lay out the media

Folders are a convention, and the convention is forgiving:

```
media/
  shows/
    aqua-teen-hunger-force/
      Season 01/
        Aqua Teen Hunger Force - S01E01 - Rabbot.mkv
        Aqua Teen Hunger Force - S01E01 - Rabbot.mkv.json      <- optional
    sealab-2021/
      S01E01.mkv
  bumps/
    aqua-teen-hunger-force/        <- folder name IS the subject show
      card-014.mp4
      into-01.mp4                  <- "into" in the name sets the position
    neutral/                       <- show-agnostic cards
    _review/                       <- unknown cards; tagged via the UI
  commercials/
    2003/                          <- year folder sets the era
      ad-0041-30s.mp4
    2005/
  idents/
    station-id.mp4
```

### Importing commercials in bulk

A break airs roughly **1,100 spots a day — six hours** — so the pool is the part
that decides whether the channel feels like TV. With `ads.cooldown_hours: 2`, each
spot may air at most 12×/day, which puts the absolute floor at ~92 unique spots and
comfortable variety at 250–350 (~2 GB).

`scripts/import-breaks.ps1` bulk-imports from the Internet Archive:

```powershell
# see what a query would pull, without downloading
.\scripts\import-breaks.ps1 -DryRun -Limit 5 `
    -Query 'title:"commercial break" AND year:[2002 TO 2004] AND title:(cartoon OR adult OR fox OR comedy)'

# for real
.\scripts\import-breaks.ps1 `
    -Query 'title:"commercial break" AND year:[2001 TO 2008] AND title:(cartoon OR adult)'
```

Recorded breaks are far more valuable than single ads: one item yields several
spots *plus* the network's own promos, which is exactly the continuity this project
exists to reproduce. **Filter by network** in the query — an unfiltered
`title:"commercial break"` returns Australian and Canadian stations (HSV-7, YTV)
that would look badly out of place.

How it splits: a break tape has a cut at every *shot* change, so raw scene
segmentation yields 1–7 s shards. The script instead snaps candidate boundaries to
real spot lengths (15/30/60 s, ±4.5 s), which recovers the actual commercials —
typically 4–8 spots per break. Each is written to `media/commercials/<year>/`, and
that year folder *is* the era tag.

#### Already downloading with something faster?

archive.org throttles **per connection** at roughly 0.4 MB/s, so the script issues
parallel range requests (~1.1 MB/s measured). A download manager such as
JDownloader will still beat it, and that is fine — use whichever you prefer and let
the script do the part a downloader cannot:

```powershell
# split tapes you already downloaded, filing each under the year in its name
.\scripts\import-breaks.ps1 -FromFolder D:\downloads\breaks

# force one era when the filenames carry no year
.\scripts\import-breaks.ps1 -FromFolder D:\downloads\breaks -Year 2003
```

`-FromFolder` takes the year from each **filename or folder path**, so
`October 2003 break.mp4` lands in `2003/`. Files are skipped if their output already
exists, so re-running after adding more is cheap.

#### Separate bumpers and commercials from one recording

For a mixed compilation, copy an authorized local video into `media/imports/` and
open **Import media** in the website. The video is analyzed for scene-cut
candidates; those are seek suggestions, not assumed clip boundaries. Use the
player to review the recording and mark each clip's start and end, then choose
**Cut clips for review**. The cuts are staged separately and appear in the
import-only review queue; no existing library media is included. Duration hints
are advisory, and every cut needs a human classification.

In the queue, choose **Commercial**, **Bumper**, or **Trash**. Commercials require a
year. For bumpers, choose a configured show or **Neutral / unknown show**, with an
optional era and placement (before, after, or in the middle of the show). A saved
commercial lands in `media/commercials/<year>/`; a saved bumper lands in the
selected `media/bumps/` folder with import-provenance tags. Trash permanently
deletes only that cut clip; the original video remains untouched in
`media/imports/`. Classified clips are added to the catalog and a new schedule is
staged; review it under **Schedule** and launch it when ready. The current live
schedule is not replaced automatically. If catalog refresh reports an error, run
`nostalgia scan`.

The website does not download the supplied URL. Obtain the authorized video file
through a method available to you, then stage that local file in `media/imports/`.
In Docker Compose, only this staging folder is writable for source videos; the
other media remains read-only except for the existing generated/derived mounts.

#### Two things that will otherwise fool you

**The year comes from the title, not the upload date.** An item called
`Super Cartoon Sunday (Break #2, 1984)` is often uploaded in 2007; taking
`publicdate` would file a 1984 tape into a 2007 folder. Titles are checked first and
upload dates only as a last resort.

**Sports and news breaks need a looser pass.** Snapping boundaries to
15/30/60 s assumes there is a cut roughly every 15–60 s, which holds for an ad
block. A long static sports graphic can run 90 s with no cut at all, so strict
snapping stopped after one spot and discarded the rest. When no cut lines up with a
spot length, the script now falls back to the cut that yields a length inside the
acceptable range. A 157 s Fox Sports break went from *1 spot, 142 s discarded* to
*5 spots, 0 s discarded*.

Accepted episode filename forms: `S01E02`, `s1e2`, `1x02`,
`Season 1 Episode 2`, and an episode number inside a `Season NN/` folder.
Anything else is reported by `nostalgia doctor` rather than guessed at.

### Filing a download into the library

A fresh download is rarely shaped like the library — one flat folder per series,
names varying between `S01E01`, `1x01` and `Episode 1`, extras mixed in. Since the
scanner refuses to guess a season or episode, `nostalgia import` does the guessing
once, up front, where you can read the proposal before anything moves:

```powershell
# always start here: nothing is written
.\run.ps1 import D:\downloads\Futurama
.\run.ps1 import D:\downloads\Futurama --apply         # copy into place
.\run.ps1 import D:\downloads\Futurama --apply --move  # move instead
```

It matches the download folder against each show's id, `title` and `aliases`, so
`Futurama 1080p WEB-DL`, `aqua.teen.hunger.force` and `ATHF` all resolve without
being told. Every file is classified and the count is printed:

| Status | Meaning |
|---|---|
| `ok` | will be filed as `media/shows/<id>/Season NN/<id> - SxxExx.ext` |
| `unknown-show` | folder matches no roster entry — add one to `shows.yaml`, use `--show <id>`, or `--show-root FOLDER=ID` |
| `unparsed` | it is a video but no season/episode can be found; usually a special or an extra |
| `collision` | the target already exists — **never overwritten**, even with `--apply` |
| `duplicate` | the same episode claimed twice; the **larger** file wins, the other is named |
| `extra` | a real video that is not an episode: a featurette, a deleted scene, a music video |
| `too-small` | below `--min-mb` *and* too short to be an episode |

`too-small` and `extra` are both "not imported" but they mean different things, and
the distinction matters when reading a dry run: `extra` is a deliberate non-episode,
`too-small` is a file that could not be identified.

**Size is not a good test for "is this an episode".** A 240p TV rip of an 11-minute
show is 9–17 MB, while a 30-second promo can be larger — an earlier version of this
command discarded 28 real Brak Show episodes that way. Files under `--min-mb` are
therefore checked by *runtime* (via ffprobe, or a `.json` sidecar): anything over
four minutes is treated as a low-bitrate episode and imported. Only files under the
floor are probed, so a normal import does not spend minutes probing the whole tree.

Two other rules earn their keep on real downloads:

- **Featurettes are excluded by folder, not filename.** `2) Hank Hill.mkv` inside
  `The Arlen School of Drawing` would otherwise parse as season 2 episode 0, and a
  74 MB "animatic" can outbid the 40 MB broadcast cut for the same slot. A folder
  named `Specials` is *not* excluded — it holds real `S00E01 - Pilot.mkv` content.
- **`1001 - Title.mkv` in `Season 10` is season 10, episode 1.** Read naively that
  is episode 100; the season folder is what splits the digits. A leading number that
  *disagrees* with the folder is reported rather than guessed, so a multi-season
  release is visible instead of silently mis-filed.

Three deliberate safeguards: it **copies** unless you pass `--move`, it **never
overwrites** a file already in the library unless you pass `--overwrite`, and it
rewrites names to the library's own `SxxExx` form instead of preserving whatever
the release group used. Use `--show <id>` when a folder name is unhelpful and
`--min-mb 0` only for a test library.

When importing several series at once, declare the ones whose folder or filenames
do not name them:

```powershell
.\run.ps1 import "D:\downloads\My Shows" `
    --show-root "King of the Hill=king-of-the-hill" `
    --show-root "Harvey.Birdman.Attorney.At.Law.Complete=harvey-birdman" `
    --apply
```

`--show-root` is repeatable and beats every heuristic, which is what you want for a
release with an ordinary inner folder name (`King of the Hill/King of the Hill/…`)
or one that only identifies the show in a mangled filename.

Then, as always: `.\run.ps1 scan`, then `.\run.ps1 plan --show` to confirm the
episode actually lands in the schedule.

**Durations** come from ffprobe. If you have no ffmpeg (or want deterministic
fixtures), a `<file>.json` sidecar with `{"duration_ms": 660000}` works:
`nostalgia scan --sidecars` writes them for you.

Probing runs in parallel (ffprobe is one process per file). `NOSTALGIA_SCAN_WORKERS`
overrides the count; the default is CPU count, clamped to 4–16. A 1,482-file
library scans in ~4 s. Unchanged files reuse their ffprobe result, keyed by path,
size and modification time; `nostalgia scan --force` deliberately re-probes them.

### Importing a bumper archive

The Internet Archive **`AdultswimBumps`** collection is 7,385 bumpers — the classic
typographic [adult swim] cards — but it is a flat dump with names like
`2003_HowTo___ATHF_Next.mp4`, so nothing is organised the way the planner reads:

| What | Where the planner looks |
|---|---|
| subject | the **folder** under `media/bumps/` |
| era | any **directory** in the path containing a year |
| position | `_Next` / `_Into` / `_After` in the **filename** |

```powershell
.\scripts\import-bumps.ps1 -Source C:\Downloads\AdultswimBumps -DryRun
.\scripts\import-bumps.ps1 -Source C:\Downloads\AdultswimBumps
```

It maps filenames onto your roster (`ATHF`, `AQUA_TEEN` → `aqua-teen-hunger-force`,
`KOTH`/`KING_OF_THE_HILL` → `king-of-the-hill`, plus `SEALAB` and `FUTURAMA`),
writes a `.tags.json` sidecar recording the position and any year *prefix*, and
files everything else under `neutral/`.

Two things worth knowing:

* **`-MaxNeutral` caps the generic pool** (default 400 of 7,194). The archive is
  ~28 GB of generic cards and the planner cannot use more than a few hundred;
  selection is deterministic and spread across the alphabet, so eras are covered.
* **Bump cards run 15 s, not 10.** The archive's text bumps are almost all
  15.0–15.4 s, so `continuity.yaml` uses `max_seconds: 16`. A 12 s cap silently
  rejects ~350 of 600 imported cards.

### The corner bug (watermark)

[adult swim] ran a persistent ``[adult swim]`` mark bottom-right of every
programme, and library rips almost never have it — one of the fastest ways to
tell a media server from a broadcast. `config/watermark.yaml` puts it back, three
ways:

```yaml
watermark:
  mode: "overlay"   # none | overlay | burn
```

| Mode | How | Cost |
|---|---|---|
| `none` | nothing | — |
| `overlay` | the streamer composites a card per item during the transcode it already runs | free; needs a build whose playout schema has `graphics` |
| `burn` | ffmpeg writes a marked copy to `media/derived/watermark/`, and that copy airs | one encode per episode + disk |

**The typeface.** The wordmark is Helvetica Neue Condensed Bold. That font ships
with nothing and is not redistributable, so it is resolved through a chain: the
real face if present, otherwise a bold Helvetica-metric face (Arial on Windows,
Liberation Sans in a container) squeezed horizontally by `condense: 0.84` — the
ratio between the condensed and plain cuts. Set `font:` to an absolute path to
use a specific file.

**Which items.** Only episodes. Commercials and bumpers were never bugged, so
they are excluded structurally rather than by a filter. `shows: []` means every
show; list ids to restrict it.

**Shows that already have a logo.** Some rips carry the network's own bug, and
marking those puts two in the corner. Name them:

```yaml
  except_shows:
    - harvey-birdman
    - the-brak-show
    - perfect-hair-forever
    - cartoon-planet
```

This is an explicit list rather than automatic detection, and that is a
deliberate choice. In a real library the existing marks are **not uniform**:

| Show | What its own bug looks like |
|---|---|
| Harvey Birdman, Perfect Hair Forever | a white `[adult swim]` wordmark |
| The Brak Show (early episodes) | a **red** wordmark |
| Cartoon Planet | a **Cartoon Network** logo |
| The Brak Show S01E02 | no mark at all — same show, different episode |

The corner crop also contains moving picture, which defeats the "is it static?"
test that cleanly separates a bug from content elsewhere. Measured across this
library, the best signal available scored Harvey Birdman 228–243 (has a mark) but
Cartoon Planet 151–167 against a real Brak mark at 38–49, and Brak S01E02 at 42
with none — no threshold separates those honestly.

Erring towards marking is the wrong way to be wrong: a **missing** logo just looks
like a clean master, while a **duplicate** is immediately, obviously broken. So add
a show here the moment you spot its logo on screen. `shows:` still wins over
`except_shows:` when both name the same show, since an allow-list is the narrower
statement.

**Overlay vs burn.** `overlay` sets `within_source_content: true`, so the mark
stays inside the visible picture and moves inward when letterbox or pillarbox
bars appear — which a fixed pixel offset cannot do. `burn` instead asks a
question per episode: `skip_when_burned_in` looks at the corner and leaves the
file alone if a mark is already there, so you never get two stacked in the same
corner. Overlay mode honours the same setting using the verdict a
`nostalgia scan --detect-marks` recorded; an episode that has never been examined
is treated as *not* marked, so a missing scan cannot switch the bug off channel-wide.

**Size and opacity.** The defaults are a 72% opacity mark at 14% of the content
width. Lower opacity is what makes it read as part of the tape rather than a
sticker added afterwards, because the broadcast bug sat *in* the picture.

```powershell
.\run.ps1 watermark            # burn mode: dry run, says what it would encode
.\run.ps1 watermark --apply    # actually encode into media/derived/watermark/
```

**Overlay is the mode that can regress silently.** It depends on a schema field
in the streamer, so a future image could drop it and the mark would simply stop
appearing while everything else kept working. `nostalgia doctor` therefore greps
the running streamer binary for the fields the layer needs and reports one of:

```
[ ok] watermark streamer composited per item (overlay mode)
[ERR] watermark overlay mode, but this streamer build has no graphics support;
      the mark will be silently ignored -- use mode: burn
```

`burn` mode has no such dependency — it rewrites the files — which is why it is
the safe choice if you would rather this be impossible.

> The card lives in `media/derived/`, **not** `data/`. The streamer mounts only
> the media tree, so a card written to `data/` is created by the scheduler and
> then unreadable by the process that has to composite it — which showed up as
> `/app/data/watermark.png: No such file or directory` and every episode
> replaced by black. `media/` is mounted read-only for the scheduler, so
> `media/derived` is remounted writable on its own.

### Changing how much of the day is commercials

**Two separate questions**, and the code answers them very differently:

| Question | Where |
|---|---|
| How is a break *divided*? | `config/continuity.yaml` |
| How much break *is there*? | the slot family, and which show sits in which slot |

The second is arithmetic, not a setting: a slot is a fixed length and the episode
is a fixed cost, so

$$\text{break} = \text{slot} - \text{episode}$$

A 22-minute episode in a 30-minute slot leaves 8 minutes of break; in a 60-minute
slot it leaves 38. `share:` and `seconds:` in a template decide where spots and
bumps sit *inside* that break — the tail pod absorbs whatever the template does
not spend, so **no template can change the total**. Measured on the default
config: 347.7 min/day (24%) whatever the shares are.

`nostalgia doctor` prints **two** figures, because they answer different questions
and conflating them makes an authentic channel look wrong:

```
[ ok] breaks   commercials 347 min/day (14.5 min/hour, in the US 14-16 min/hour band);
               bumps a further 36 min/day
[ ok] breaks   break budget 384 min/day (16.0 min/hour, 27% of the day)
               = slot minus episode, so pod shares only redistribute it
```

**Commercial load** is what matters for authenticity: US cable ran roughly
14–16 min/hour of spots. **Break budget** is the arithmetic total that templates
divide; the difference is bumps, which on [adult swim] were signature continuity
rather than overhead. The default config lands at 14.5 min/hour — inside the band
— and `doctor` escalates to `warn` outside 12–17.

To actually change it, pick one of:

```yaml
# config/days/weekday.yaml
- start: "05:00"
  end: "09:00"
  family: hour        # 22-min episode in a 60-min slot => 38 min of break
  shows: [futurama]
```

* **`family`** — the blunt lever. `short` (15 min), `half` (30), `hour` (60).
* **`slot:` per show** in `shows.yaml` — which family a show expects to sit in.
* **Which shows run where** — a block of 11-minute shows in 15-minute slots is
  ~27% break; a 22-minute show in a 60-minute slot is ~63%.
* **`mid:` breaks** add spots without changing the slot; they split the episode
  rather than extending the break.

### Pointing a block at its own break structure

A daypart can name a template, which is how you give one part of the schedule a
different rhythm without touching any other:

```yaml
# config/continuity.yaml
continuity:
  heavy-breaks:
    name: "Heavy breaks"
    segments:
      - kind: ad_pod
        share: 0.10        # short pod, then the show
      - kind: episode
      - kind: ad_pod
        share: 0.80        # most of the break at the end
```

```yaml
# config/days/weekday.yaml
- start: "00:00"
  end: "05:00"
  template: heavy-breaks   # wins over the show's slot family
  family: short
  shows: [aqua-teen-hunger-force]
```

Resolution order is **daypart `template:` → show `slot:` → slot `family`**. A
`template:` naming something that does not exist falls back rather than failing.

### Telling a generated bump from a real one

A generated card sits in the same pool as the archive. If it were
indistinguishable it would quietly rewrite history — you could no longer tell
what actually aired in 2003 from what the renderer invented last week. Every
generated card therefore carries a small tag in the **top-right**, the corner the
real cards never used ([adult swim] kept its own bug bottom-right):

```yaml
# config/bumps-era.yaml
artifact: true
artifact_text: "SG"       # Space Ghost, the [adult swim] mascot
artifact_opacity: 0.32    # reads as grime; unmistakable when you look
artifact_box: true        # thin tag; no archive card ever had one
```

Three properties make it the right kind of tell:

* **It is drawn into the picture**, not added by the player — so it survives any
  transcode and appears in a screenshot, which is exactly where you would check.
* **It is quiet.** A third opacity, small. A viewer reads compression grime.
* **No real card had a bordered tag**, so it is unambiguous once you know.

Declared once at the top level and inherited by every era style; a style may
override any of the keys if one era should read differently.

### The web UI wears a broadcast test card

`nostalgia serve` renders a SMPTE NTSC test pattern as its chrome — the seven 75%
colour bars, the castellation strip, and the PLUGE/black-level band — over a CRT
with scanlines.

The bars use the **75% amplitude** levels from SMPTE ECR 1-1978, not the
fully-saturated primaries people remember from a set pushed too far; a monitor
fed real 100% bars looks wrong, and so would the page.

PAL is available but not the default:

```yaml
# config/channel.yaml
test_card: pal     # EBU bars: white lead, no castellations
```

NTSC is correct for this channel — [adult swim] was a US 525/60 NTSC service, and
**Japan broadcast NTSC-J, which is the same system**. PAL exists for a PAL variant
of the channel, not because it would be more accurate here.

### Programming the channel from the web page

Docker runs the page as its own service, so it is up whenever the stack is:

| Page | URL |
|---|---|
| On now | `http://<host>:8099/` |
| Schedule | `http://<host>:8099/schedule` |
| Bump review | `http://<host>:8099/bumps` |
| Commercials | `http://<host>:8099/commercials` |
| Import media | `http://<host>:8099/imports` |
| Lines | `http://<host>:8099/lines` |
| Config | `http://<host>:8099/config` |

Published on `${WEB_PORT:-8099}`, and bound to `0.0.0.0` inside the container —
a `127.0.0.1` bind there is the *container's* loopback, so it would be
unreachable from the network however the port is published.

Running natively instead:

```bash
nostalgia serve --host 0.0.0.0 --port 8099
```

While a schedule-changing action runs, the page shows a checklist of backend
steps. It marks completed work and the current operation, including each day
being planned; it does not guess at a percentage or an end time. Config saves,
schedule save-and-launch, pending schedule launch/discard, episode skips,
continuity changes, and commercial toggles all use this feedback. A completed
step list does not mean a staged config change is live: those still require an
explicit launch.

Go to **Schedule** (`/schedule`). This is the one place you can change *what the
channel is* without editing YAML.

Two things worth knowing:

- **Slot sizes follow the content.** A lineup cannot inherit the day files' slot
  sizes: a 22-minute episode in a 15-minute slot overruns and the planner will
  refuse to emit. In lineup and shuffle modes the grid is generated from each
  show's own `slot` family and filled to the millisecond, ending with a shorter
  slot if the day needs one.
- **Save & launch is one action.** The page writes `config/programming.yaml`, plans
  the horizon once, and launches that build. The current programme finishes before
  the new schedule takes over. Nothing is saved if the form is invalid — the page
  shows the error and leaves the file alone.

The mode is recorded in a file rather than in a database, so a wipe of
`data/catalog.db` does not forget your schedule, and `git diff` shows what you
changed.

### Every other setting

**Config** (`/config`) edits `channel.yaml`, `ads.yaml`, `bumps.yaml` and
`watermark.yaml`, grouped by what the setting is *for* rather than by file:

| Category | Contains |
|---|---|
| The channel | name, guide ids, era year, horizon |
| What airs between the shows | commercial pool and era tolerance, generated cards |
| The picture | the corner bug — on or off, and its text |
| The schedule | which weekdays each day file applies to |

**Main settings first, then Advanced.** Everything you are likely to change is on
the page as soon as it loads; the numbers behind the scenes are in a collapsed
**Advanced options** section: the broadcast grid, pod fitting and trim, smooth
breaks, extras, bump matching, the corner bug's type and placement, the encode, and
the local-model address used by the Lines page. Nothing is hidden — open the
section and every one of those is there.

There is **one save button** for the whole page (at the top of the scroll and
again at the bottom), not one per file. It writes only the files whose fields you
actually changed, so a save cannot disturb a file you did not touch. The page posts
one namespace (`<file>::<key>`), which is how the two `era_drift_years` settings
stay separate.

Era tolerance appears **twice, separately**: `ads.era_drift_years` governs
commercials, `bumps.era_drift_years` governs continuity cards. They are not one
setting because the two pools are tagged to different depths — the card archive
predates the era wholesale, while commercials are filed by year — so a shared number
forced a compromise on both. `0` means the era year only; untagged material is always
eligible, because "unknown year" is not "wrong year".

Saving config changes stages a new schedule (see [Replan, then launch](#replan-then-launch));
the stream keeps playing what it was playing until you launch it.

The page is a *form over the files*, never a second source of truth. Editing
through it changes only the key you touched — comments, key order, quote style and
anything the page does not display are preserved, so hand-editing and the page
never fight. A blank optional field removes the key rather than writing `''`.

Everything is validated before the save is claimed: a submission the config model
would reject is rolled back with every file left exactly as it was, because a saved
file that cannot load would break the channel at the next plan with no clue which
edit did it. A change that is only wrong in combination — a day file naming a show
that does not exist — is caught here too, since the whole config is re-validated
after the write.

Each changed YAML file is written to a sibling temporary file and atomically
replaced, so a reader never sees a half-written individual file. A submission that
touches several YAML files is still committed one file at a time; validation errors
are rolled back, but an abrupt process or machine failure during that brief commit
could leave only part of the multi-file edit in place.

Two smaller behaviours worth knowing, both of which used to bite:

* **A blank optional field removes the key** rather than writing `''`, and a field
  still at its default is not written at all, so saving the page does not pin every
  default into the YAML.
* **The browser never blocks a save.** The form is `novalidate` and the number
  inputs carry no `step`: one value off a spinner step made the whole form refuse to
  submit, with an error about a control the browser could not focus — inside a
  collapsed Advanced section, so it looked like a dead button. Bounds are checked
  on the server, where the reason can be shown.

### Finding the commercial that makes a break lurch

**Commercials** (`/commercials`) lists the last 20 commercials that have actually
aired, newest first, with the file name, the channel time it went out and how long
it played. The cap is deliberate: the question the page answers is "which of the
spots that just played was the bad one", and that answer is always near the top. A
spot that played shorter than its file is marked *cut to N s* — that is the visible
symptom of a pod that could not fit what it was given.

Each row has a **Disable** button. Disabling writes a flag on the media row;
`Catalog.assets()` filters on it, so the file leaves the pool at the very next plan
with no rescan. The file stays catalogued and the row stays visible under
`?all=1`, so re-enabling costs one click. Disabling is the reliable fix for a break
that jumps: a recorded break stored as one long "commercial" cannot be detected
automatically, only heard.

Everything switched off is listed in its own **Switched off** section, which is
never filtered. That section is the undo list: a spot disabled before its first
airing appears in neither the history (nothing has aired) nor the long-file list
(capped at the longest 40), so without it the only control that reverses the click
would be unreachable.

The page also lists **long files** — anything longer than the longest pod the
channel books — as *likely a whole recorded break*. These are suggestions, not
verdicts: a real 45-second spot in a 30/60/90 channel is long, not broken. Check the
file before switching it off.

`nostalgia scan --detect-spots` writes the same hint into the catalog in bulk and
prints what it found. It never disables anything. Scene-cut counting and silence
detection were both tried for this and rejected: neither separates a 70-second
recorded break from a 70-second single spot. Duration is arithmetic — a file longer
than the longest pod cannot play whole — so it is the only honest signal available.

### Making breaks flow

A break is a run of separate files, and the streamer plays each one as its own
encode. Every file boundary is a place where a player can stutter, and a spot
recorded at 4:3 next to one recorded at 16:9 changes the width of the black bars
at the cut. Two steps remove both causes.

**1. Conform** re-encodes every commercial and bump once, to one shape:

```bash
docker compose exec scheduler nostalgia conform --jobs 3     # resumable
docker compose exec scheduler nostalgia conform --status     # how far along, per kind
```

- **Wide** sources (16:9 and wider) fill a 1280x720 frame. **4:3** sources are shown
  as 4:3 with the same fixed pillars every time, so the bars do not move between
  spots. Anything narrower keeps its shape.
- One frame rate (29.97) with an exact frame count, one codec, and loudness levelled
  to the same target on a measured pass, so one spot is not louder than the next.
- A 100 ms dip at each end of a **commercial** so a cut between two spots is a soft
  cut. Bumps are cut hard, as they were on air.
- Copies go to `media/derived/conformed/`. Your originals are never touched, and a
  deleted copy simply falls back to the original. The recipe is hashed into each
  copy, so changing the frame size or `dip_ms` re-conforms only what is stale.
  `--force` redoes everything. Expect roughly 12 MB per file.
- Spots with **no usable audio** (a near-silent compilation slice) are switched off
  so they do not air as a picture with dead air. They are listed, and the
  **Commercials** page switches any of them back on. `--keep-silent` skips this.

**2. Merge** joins each break into a single file at playout time:

```yaml
# config/ads.yaml
ads:
  merge_breaks: true    # false = every spot is its own file, as before (a no-op until conformed)
  dip_ms: 100           # the soft cut at each end of a spot (applied at conform time)
  merge_max_minutes: 8  # a run longer than this is split rather than built whole
```

With it on, consecutive conformed spots become **one** stream-copied file, so a
five-spot break is one item instead of five. The schedule itself is unchanged: the
guide, the airing history and the per-spot switches still see every spot. Only
the playout JSON collapses runs. Anything not conformed yet airs file by file, so
turning this on while a conform is half done is safe. Once the whole commercial
pool is conformed, trimming a spot to fit a pod is no longer needed and is turned
off.

Merged files are cached under `media/derived/merged/` and pruned automatically.
`nostalgia doctor` reports how much of the library is conformed and whether
merging is on.

The **Commercials** page also groups spots by the recording they were cut from.
Many archives are numbered slices of one recorded break, which is the usual cause
of a spot that begins mid-sentence. Switching off a whole family is one click.

### Bump text and music

Generated bump cards can say something and have music under them, instead of a
silent position word and a title.

```yaml
# config/bumps.yaml
bumps:
  generated:
    lines: true        # print a sentence from the line bank (false = the plain card)
    variants: 3        # sentences per show and position, so a card does not repeat
    music: true        # lay a music bed under the card, if the library has any
    music_from_bumps: true   # also borrow the audio of your own archive bumps
    ollama_url: http://host.docker.internal:11434
    ollama_model: ""   # blank = the first model Ollama has installed
```

**Lines** live in `config/bump-lines.yaml`, grouped by when the card airs:
`INTO` (the show is about to start), `NEXT` (another show follows), `AFTER` (the
episode just ended), `OUT` (the show is coming back from a break) and `ANY` (says
nothing about what is on). `{show}` is replaced with the title. A set of original
seed lines ships in the file.

Every line is checked against what its position may truthfully say. A `NEXT` card
can never say "you just watched", an `AFTER` card never says "up next", and a line
that names a different show is refused. The check runs on the seed lines, on
model proposals, and again at plan time. An `OUT` card airs both at the start of a
break and when the show returns, so it may talk about coming back but never about
ending or what is next.

**The Lines page** (`/lines`) asks a local model (Ollama) for more. What comes
back is filtered by the same check, queued, and only enters the bank when you
click **Approve**. The model is never in the playout path: generation happens on
that page, the sentences are plain text in the YAML, and a card renders the same
way every time. The command line does the same:

```bash
nostalgia lines generate --position NEXT --count 12
nostalgia lines list          # what is in the bank
nostalgia lines check         # run the truth check over the bank
```

**Music** comes from your own files. Nothing is downloaded and nothing ships with
the repository:

- Put audio (`mp3`, `m4a`, `wav`, `flac`, `ogg`) in `media/music/`. Subfolders
  are fine.
- `nostalgia music harvest` extracts the bed from those of your own archive bumps
  that are text on black, because their audio is just the music. It never takes
  audio from show footage, since that is dialogue. Beds are levelled to one
  loudness, remember the year of the bump they came from, and are listed with
  `nostalgia music list`.
- With `music_from_bumps: true` (the default) the audio of your own archive bumps
  is used as a bed too, so a card can sound like the channel it sits in even when
  `media/music/` is empty. Harvesting only ever found beds in text-on-black bumps;
  this reads the audio straight out of the bump files themselves, which is why a
  card for *Aqua Teen* can be bedded with the music of a real *Aqua Teen* bump.
  `nostalgia music list` prints both kinds, the borrowed ones with the show they
  came from.

A card picks its bed deterministically (era first), starts at an offset inside the
track, and fades in and out. A near-silent bed is dropped rather than boosted into
hiss, and the renderer tries the next candidate instead of shipping a silent card.
Beds from your bumps are ranked by subject: a card for a show uses a bump of that
same show, then a bump that names no show, and never a bump of a different show.

### Replan, then launch

Every change to the schedule is prepared before it affects playout. The Schedule
page's **Save & launch** plans once and deploys that same build automatically; other
pages stage changes for an explicit launch. This matters because the streamer
re-reads the playout file at every item boundary and positions itself by wall clock:
rewriting that file *is* changing the channel, and it lands on whatever is airing
next — which may be the middle of an episode.

Config, Bump review, Commercials and episode skips **stage** a new schedule:

```text
playout/pending/    the staged days, waiting
xmltv/pending/      the staged guide, waiting
playout/deploy.json  written only when a stage has fully succeeded
```

The live `playout/` and `xmltv/` folders are not touched, so the stream is
unaffected. A **Schedule changes pending** notice then appears on *On now*,
*Schedule* and *Config*, naming how many days are staged and when they would switch
over. It carries the two buttons that matter:

| Button | What it does |
|---|---|
| **Launch new schedule** | rebuilds the staged days from the settings as they are now, then swaps them in |
| **Discard** | deletes the staging folder; the stream keeps playing what it was playing |

Expand **Preview staged changes** on the notice to see added, removed and replaced
items compared with the live day files, plus a short list of examples. It is a
read-only preview; launch still rebuilds from the current settings.

**The switch lands on a boundary.** The boundary is the end of the programme that is
on air when the launch happens — never a break, because half a break followed by a
different schedule is worse than finishing it. A programme ending within five seconds
switches immediately; with nothing on air the next whole minute is used, which is
always an item boundary. The item already on air when the boundary passes is carried
over **whole**, so the screen is never replaced mid-episode. Everything after it comes
from the new schedule, so there is no gap and no overlap.

Two honest limits:

* **ErsatzTV buffers about 40 seconds.** That much of the old schedule can still play
  after the boundary. The switch is clean, not frame-exact.
* **A player already watching keeps its own buffer**, so the change can arrive at its
  next reconnect rather than live.

The unattended path is unchanged: the scheduler's `emit` every `PLAN_INTERVAL_SECONDS`
still writes the live files, because a horizon that stopped rolling overnight would
take the channel down. Launching is for a change *you* just made.

### Skipping the episode that is on

**On now** (`/`) has a **Skip this episode** button under the title. It swaps in the
next episode of the same show, and — like every other schedule change — stages it, so
it appears under **Schedule changes pending** until you launch it.

A live channel cannot skip the way a video player can: the whole day is written in
advance and ErsatzTV plays it by wall clock, so the only honest implementation is to
change what the playout file says. Two consequences are worth knowing before you
press it:

* The change reaches the stream at the next launch, and a player picks it up at its
  next reconnect.
* The skip is recorded in `data/skips.json` and **consumed once**. The next build
  marks it used and the schedule returns to normal behind it — this is not a
  programming change.

Mechanically it keeps ownership of the same wall-clock span: the replacement
episode gives back its slot *and* its mid-roll pods (those exist to pad a 22-minute
episode to 30, so holding onto them would push everything after it late), then the
break is rebuilt from the new episode's own length. The day still ends exactly where
it did, with no gap, so nothing goes black.

The recorded `episode_key` is what makes it safe: if the plan has moved that slot
onto a different episode by the time the build runs, the skip is refused with a
warning rather than swapping out something nobody clicked on.

### Bump placement

The **Bump review** page carries the placement panels, one per slot length. They
answer "how many cards, and where" directly, instead of asking you to insert
`bump`/`ad_pod` segments into `continuity.yaml` in the right order:

| Row | Position | Reads as |
|---|---|---|
| before the show | `INTO` | card naming the show that is about to start |
| after the show | `AFTER` | card looking back at what just aired |
| after the closing break | `NEXT` | "next up" card |
| mid-break: going in / coming back | `OUT` / `INTO` | cards either side of the mid-roll pod |

The four positions are not interchangeable, and the scheduler enforces it rather
than trusting the library:

| Position | Says | Where it can truthfully sit |
|---|---|---|
| `INTO` | "stay tuned for *show*" | before the episode only |
| `OUT` | "we now return to *show*" | the mid-roll break, and the card that resumes it |
| `AFTER` | "you just watched *show*" | once the episode has ended |
| `NEXT` | "next: *show*" | after the episode, through the closing break |

So a card reading "we now return to King of the Hill" is refused after King of the
Hill has finished — the episode is over, nothing is coming back. That is a
*scheduling* refusal, not a tagging one: it holds even on a pool too thin to fill
the slot, and naming the right show does not rescue it. Generated cards follow the
same wording (`position_words` in `config/bumps-era.yaml`), which is why `AFTER`
reads "YOU JUST WATCHED" and only `OUT` says "WE NOW RETURN TO".

A mid-break with zero cards on both sides is removed rather than written as an empty
pod, and an unmentioned mid-row is *unchanged*, not cleared — so editing the
before/after counts never quietly deletes a hand-written mid-roll.

`continuity.yaml` is mostly prose explaining why each break is shaped the way it is,
and the heading above a template is stored at the end of the *previous* template.
Rebuilding therefore has to carry those comments across; dropping them on every save
would make the file progressively less explicable. `tests/test_continuity_edit.py`
pins that at the comment-count level.

Three modes, and they are exclusive:

| Mode | What airs | When to use it |
|---|---|---|
| **Day files** | `config/days/*.yaml` | Recreating a real broadcast block |
| **Lineup** | Shows you pick, cycled | "Just play these shows" |
| **Shuffle all** | The whole collection, continuously | Leave it running |

**Lineup** is the interesting one. Add shows, and pick how each one's episodes
come out:

- `random` — any episode
- `by season` — pick a season first, then an episode inside it, so a show with one
  long season cannot dominate its own airtime
- `sequential` — in order, wrapping, so you watch the show progress

You can also **pin specific episodes** (`S` and `E` boxes). Pinned episodes play
verbatim and in the order listed, then the cycle repeats.

**Shuffle all** takes one turn per show per pass. Turn order is by show id and is
deliberately *not* weighted by episode count: a ten-season show would otherwise
swallow a stream that is meant to feel varied. Leave every box unticked to mean
the whole roster — that also keeps working as you add shows.

### Extras instead of commercial breaks

Sometimes a break should not be commercials at all. Put music videos, DVD extras,
station specials — anything that is not a spot — in `media/extras/` and a break can
occasionally air one of those instead.

It is a **yes/no switch** first, and a rate second:

```yaml
# config/ads.yaml
ads:
  extras_enabled: true      # false (default) = full commercials at every break
  extras_chance: 0.15       # ~1 break in 7. Only read when the switch is on
  extras_cooldown_hours: 24 # no extra repeats inside a day
```

Tick **Air extras instead of some commercial breaks** on the config page to say
yes; leave it unticked and the channel operates normally with full commercials at
every break. Leaving `extras_chance` at its default gives you one break in seven
without having to pick a number.

The two settings are separate on purpose: "do I want this at all" is a yes/no, and
"how often" is a rate you tune afterwards. Folding them into one number meant
turning the feature back off destroyed the rate you had chosen. With the switch off,
`extras_chance` is ignored entirely — so you can leave a tuned rate in place and
flip the feature on and off without losing it.

Subfolders are labels, not subjects, so `media/extras/music-videos/` and
`media/extras/dvd-extras/` both work. Each file is one *piece*: it airs whole. A
video is never cut down to fit a break, because that is the same lurching edit the
commercials work was meant to remove.

What the roll does and does not do:

- **It is per break, not per slot.** A 30-minute template has two or three pods and
  they are separate breaks, so `0.15` means one break in seven. The roll is seeded
  from the date, the slot and the pod's position, so the same day always produces
  the same breaks and a rebuild reproduces them exactly. Editing a continuity
  template does not reshuffle which breaks are special.
- **A replaced break keeps its own length.** The extra fills the budget the
  commercials would have used, so the next programme starts when it would have
  started anyway. If the piece is shorter than the break, spots top it up — which
  is what a station does.
- **Bump slots are never replaced.** They are continuity, not filler.
- **Neither is a mid-episode break.** A four-minute music video that interrupts a
  show is a bigger interruption than the show itself.
- **Nothing is ever cut.** If every extra is longer than the break, the break airs
  commercials and says so in the plan warnings.

The **Commercials** page lists the extras pool with a switch per file and states
whether extras are on and how often breaks are being replaced — including "switched
off" when they are, so a pool that is sitting there unused says so rather than
looking like every other card. `nostalgia doctor` reports the same three states:
in use, switched on with an empty folder (a warning, because nothing would ever
happen), and a pool ready but switched off.

## 2. Configure the channel

### Adding a second channel

The project ships with two channels: Adult Swim (channel 1, the root config) and
Cartoon Network (channel 2, under `config/channels/cartoon-network/`). The
registry is `config/channels.yaml`:

```yaml
channels:
  - id: adult-swim
    config: "."
    enabled: true
  - id: cartoon-network
    config: "channels/cartoon-network"
    enabled: true
```

Run a command against one channel with `--channel`:

```powershell
.\run.ps1 scan --channel cartoon-network
.\run.ps1 doctor --channel cartoon-network
.\run.ps1 emit --channel cartoon-network
```

Every per-channel command (`scan`, `emit`, `doctor`, `bumps`, `conform`, `lines`,
`music`, `tag`, `import`, `review`, `autotag`, `watermark`, `shows`) defaults to
every enabled channel when `--channel` is omitted. `health` is the exception: it
probes the root channel only, so a secondary channel with no media yet cannot
make the stack unhealthy.

One web UI serves both channels on port 8099. Use the channel switcher in the
header, or `?channel=<id>` in the URL (`/config?channel=cartoon-network`). The
`nostalgia serve --channel <id>` still pins a single channel if you want a
dedicated instance.

Shared settings live in the `defaults:` block of `config/channels.yaml` (era
window, encoding, grid quantum, pod targets, bump cooldowns). A channel's own
file wins wherever it says something, so a channel can always opt out. Continuity
templates are shared the same way: a secondary channel with no `continuity.yaml`
inherits the root channel's, and dropping one in its folder overrides it.

Alerts are project-wide: `config/alerts.yaml` at the top level applies to every
channel, and one rendered bulletin is spliced into all of them. Advisories
(注意報) can be given a quieter treatment: `advisory_style: ticker` renders a
WeatherStar-styled crawl bar and has the streamer composite it over whatever is
playing for `ticker_seconds` (default 120 s) -- nothing is inserted into the
schedule, so the show keeps running. Warnings (警報), 特別警報, earthquakes and
tsunami always take the EAS card.

Prepare a channel's media with `scripts\prepare-channel.ps1 -Channel <id>` (run
with `-DryRun` first). Its collections live in `scripts/channels/<id>.json`, so
adding a channel is a manifest plus a config folder rather than a new script.
`prepare-cartoon-network.ps1` is a thin wrapper for the CN manifest. The import
scripts take `-Channel <id>` and default their destination to that channel's
media folder.

Edit `config/channel.yaml`:

```yaml
channel:
  grid:
    anchor: "2001-09-02"      # day 0
    quantum_minutes: 15       # :00/:15/:30/:45
    timezone: Asia/Tokyo
  horizon_days: 3
```

The timezone is declared **twice** and the two must agree: `grid.timezone` decides
what "23:30" means for the schedule, and `TZ` in `.env` sets the container clock
that timestamps the logs. A `.env` left over from the template silently overrides
the compose default, so check both if the schedule and the logs disagree.

JST has no DST, so every day is exactly 24 hours and the grid's DST handling never
fires. `tests/test_web_theme.py` asserts this, since a wrong zone id would resolve
to something with DST and produce 23- and 25-hour days twice a year.

Edit `config/shows.yaml` to match your library. The `id` (the YAML key) must match
the folder name under `media/shows/`.

Edit `config/days/` for the daily blocks. Every daypart must start on a grid
boundary and span a whole number of slots; the validator says exactly which
daypart is wrong if not.

## 3. Scan, plan, emit

```powershell
.\run.ps1 scan
.\run.ps1 plan --date 2003-06-16 --show     # read the timeline first
.\run.ps1 emit
```

`scan --detect-spots` additionally flags commercials longer than the longest pod the
channel books, as candidates for the Commercials page. It is advisory and changes no
playback setting.

`plan --show` prints the whole day: clock, duration, kind and show. This is the
cheapest way to tune — no streaming, no waiting.

Expected output shape:

```
2003-06-16  00:00:00->00:00:00  911 items  96 episodes  24:00:00
  00:00:00    30.0s  ad       commercial
  00:00:30     4.2s  bump     Sealab 2021        (subject=sealab-2021,...)
  00:00:34   660.0s  episode  Sealab 2021
```

## 4. Run the streamer

### Docker

```bash
cp .env.example .env      # MEDIA_DIR, TZ
docker compose up -d --build
```

### Windows, natively

Download the `windows-x64` zip from
[ErsatzTV/next releases](https://github.com/ErsatzTV/next/releases) and extract it
into `.\ersatztv\`. It needs to sit next to its own `ffmpeg.exe`.

```powershell
.\run.ps1 stream
```

### URLs

| Purpose | URL |
|---|---|
| Channel list (M3U) | `http://<host>:8409/channels.m3u` |
| Guide (XMLTV) | `http://<host>:8409/xmltv.xml` |
| Channel 1 HLS | `http://<host>:8409/channel/1.m3u8` |

With Docker Compose, port 8409 is served by the telemetry proxy in front of
ErsatzTV. Successful HLS segment requests are matched to the schedule and counted
on the website's Rotation page. Requests can be buffered ahead, so this is not
proof that a person watched the entire item. The native `run.ps1 stream` command
connects directly to ErsatzTV and does not produce these observed-start counts.

> **Use a LAN address, not `localhost`, for anything except this machine.**
> ErsatzTV builds the playlist from the address it was requested *by*, so
> `channels.m3u` fetched as `localhost` returns stream URLs pointing at
> `localhost`. On a TV that means "fetch the video from yourself" and it fails.
> `nostalgia emit` prints the right address at the end of its run.
>
> The host **name** is not a substitute either: on a machine with WSL or Hyper-V
> it resolves to several addresses, and only one of them is on your real network.
> Reserve a DHCP lease for the machine, or use the address `emit` reports.

## 5. Connect a player

**Chromecast with Google TV / Android TV**

Install the IPTV app *on the TV* rather than casting from a phone or desktop —
native playback handles a live stream better than a cast session, and you keep
the guide.

1. From the TV's app store, install **TiviMate** (nicer UI and EPG; polish needs
   its paid tier) or **IPTV Smarters Pro** (free).
2. *Add playlist → M3U URL* → `http://<host>:8409/channels.m3u`.
3. If programmes show "no information", add the EPG URL by hand:
   `http://<host>:8409/xmltv.xml`.

The playlist already carries `url-tvg`, so most apps pick the guide up
automatically. Casting from the phone app works too, but the phone has to stay
awake, so it is a fallback rather than the intended setup.

#### The guide, and why it can look empty

`http://<host>:8409/xmltv.xml` is a single file describing the **whole horizon**
(`channel.horizon_days`, 3 by default), starting today. It is rewritten, not
appended to, so it always describes exactly the days the playout files describe.

TiviMate settings that matter:

| Setting | Value |
|---|---|
| EPG source | `http://<host>:8409/xmltv.xml` (not a local file) |
| Update interval | 6 hours, or "on app start" |
| Timezone | the TV's own; the guide is already stamped `+0900` |

If the guide comes up blank, it is almost always one of these:

* **A stale playlist.** Re-add the M3U after the channel restarts; the app caches
  the guide URL from the playlist it was given.
* **An old emit.** Before this was one file per horizon, each day overwrote the
  same path, so only the *last* day survived and the guide began 48 hours in the
  future. `nostalgia emit` now writes all days at once; run it (or wait for the
  scheduler) and refresh the guide.
* **The TV cannot reach the host.** Fetch the XMLTV URL in the TV's browser. The
  playlist hands out whatever address you requested it *by*, so a `localhost`
  playlist points a television at itself.

Each programme carries a title, the `SxxEyy` sub-title, a description, a category
and an `xmltv_ns` episode number, so episode-level "new episode" marks and sorting
work where the app supports them.

**Jellyfin / Emby**

1. Dashboard → Live TV → add tuner, type **M3U**, URL `http://<host>:8409/channels.m3u`.
2. Add guide data provider, type **XMLTV**, URL `http://<host>:8409/xmltv.xml`.

**Plex**

Plex needs an HDHomeRun-style tuner. ErsatzTV Next does not emulate one, so put
Dispatcharr in front:

```bash
docker compose --profile plex up -d
```

In Dispatcharr (`http://localhost:9191`):

* add an **M3U** source → `http://ersatztv:8409/channels.m3u`
* add an **XMLTV** source → `http://ersatztv:8409/xmltv.xml`
* create an HDHomeRun output for those channels

Then in Plex: Settings → Live TV & DVR → set up a tuner at `http://<host>:9191`
and point the guide at Dispatcharr's XMLTV URL. Plex Pass is required.

**VLC**: `Media → Open Network Stream → http://<host>:8409/channels.m3u`. Good
for proving the stream works; it is a player rather than a TV front end, so it
shows no guide and its Chromecast support does not handle live HLS properly. Use
the on-TV app above for actual viewing.

## Keeping it running

`docker compose` restarts the scheduler on failure and it re-runs `emit` every
`PLAN_INTERVAL_SECONDS` (default 6 hours) to keep the horizon rolling. ErsatzTV
Next picks up new playout files without a restart, so regeneration never interrupts
playback.

For a native install, a scheduled task running `emit` daily is enough.

### Proxmox: the reference deployment

A Proxmox host is the intended home for a channel that has to stay up: it boots
the container on power loss, and the container's Docker daemon brings the stack
back with it.

The container needs three things beyond a plain LXC:

| Need | Why |
|---|---|
| `features: nesting=1` | Docker inside LXC |
| `/dev/dri` bind-mounted | QuickSync. Without it the streamer silently falls back to software x264 |
| `onboot: 1` | Start the container when the host boots |

`/dev/dri` is passed to the *container* by Proxmox and to the *streamer* by
`docker-compose.yml`. Both are required: the first makes the node visible inside
the LXC, the second makes it visible inside the streamer container. The streamer
runs as uid 1000, so it also needs the host's `render` group, which is what
`RENDER_GID` in `.env` is for:

```bash
getent group render          # on the Proxmox host, e.g. render:x:993:
echo "RENDER_GID=993" >> .env
```

Then set the encoder in `config/channel.yaml`:

```yaml
encoding:
  accel: qsv        # Intel QuickSync; vaapi/nvenc also accepted
```

Confirm it took effect by looking at the pipeline the streamer actually runs:

```bash
docker logs nostalgia-ersatztv 2>&1 | grep -o 'optimized pipeline.*' | tail -1
# want: -init_hw_device qsv=hw -hwaccel qsv ... vpp_qsv=...
```

If that line says `-vcodec libx264` instead, the render node is not reaching the
streamer and it is encoding in software.

### Auto-deploy from git

The box is the home for the project, so a push to `main` should reach the
channel without anyone logging in. A systemd timer does that:

```bash
# /usr/local/bin/nostalgia-autosync
cd /opt/nostalgia-machine
git fetch --quiet origin main
[ "$(git rev-parse HEAD)" = "$(git rev-parse origin/main)" ] && exit 0
git merge --ff-only --quiet origin/main
docker compose up -d --build
```

```ini
# /etc/systemd/system/nostalgia-autosync.timer
[Timer]
OnBootSec=2min
OnUnitActiveSec=5min
Persistent=true
```

`--build` matters: `up -d` alone reuses the old image, and a config-schema change
then crash-loops against a stale one.

### Windows host settings that break a 24/7 channel

Two defaults will make the channel disappear for reasons that look like a bug:

```powershell
# Windows sleeps after an hour on AC power, taking the channel with it.
powercfg /change standby-timeout-ac 0
powercfg /change hibernate-timeout-ac 0
```

* **Sleep** — the streamer cannot reconnect a sleeping machine, so a TV shows a
  network error rather than the channel.
* **DHCP** — the advertised address can change, silently orphaning every saved
  playlist. Reserve a lease on the router.

### Docker Desktop does not come back after a reboot

The channel is only as available as the Docker engine under it. Two settings decide
whether a reboot restores it on its own:

* **Start Docker Desktop when you sign in** (Settings → General). With this off, a
  reboot leaves the engine stopped and every container down until you launch it by
  hand — the channel is simply gone, with no error anywhere in the project.
* **Windows Update.** An update that restarts the WSL engine takes the containers
  with it. Docker's own recovery usually restarts them, but it can fail with
  `wsl.exe --terminate docker-desktop failed: The file cannot be accessed by the
  system`, after which the engine stays stopped.

To tell this apart from a scheduling problem, check the engine first:

```powershell
docker info --format '{{.ServerVersion}}'   # fails when the engine is down
docker compose ps                           # every service should be Up/healthy
```

If the engine is down, start Docker Desktop and run `docker compose up -d`. The
playout files are untouched by an outage, so the channel resumes where the clock
says it should rather than replaying from the start.

`nostalgia health --streamer` answers the same question from the project's side: it
fails when no playout covers now *or* when nothing is answering on the published
port.

### A rebuilt image is needed after pulling changes

`docker compose up -d` reuses the existing images. After pulling a commit that
changes the config schema, the old image rejects the new config and the containers
crash-loop with, for example:

```
Configuration is invalid:
  - bumps.generated.music_from_bumps: Extra inputs are not permitted
```

Rebuild before starting: `docker compose up -d --build`.

Firewall: Docker Desktop's own inbound rule already covers the Private and Public
profiles, and the network is normally Private, so no rule usually needs adding. If
a TV still cannot connect, check that the network is not marked **Public** and
that the port is published (`docker ps` shows `0.0.0.0:8409->8409/tcp`).

## Tuning

| Symptom | Fix |
|---|---|
| Falls back to neutral bumps often | add bumps for that show, or `nostalgia bumps` to generate them |
| Same commercials too often | add spots, or lower `ads.cooldown_hours` |
| Breaks feel short | raise `pod_targets` in `ads.yaml` or add `ad_pod` segments in `continuity.yaml` |
| Slot ends early / late | the planner would have refused; check `plan.warnings` |
| Want a different era | `config/bumps-era.yaml`, and `bumps.generated.era_year` |
| High CPU | set `normalization.video.accel` in `lineup/channels/1/channel.json` to `qsv`/`nvenc`/`vaapi`; lower `bitrate_kbps` |

## Troubleshooting

`nostalgia doctor` checks config validity, ffmpeg presence, per-show episode
counts, bump/ad availability, untagged bumps, and the rotation cycle length. Run it
first; it names the file and field that is wrong.

Common causes:

* **"no episodes are catalogued"** — folder names under `media/shows/` must match
  the show ids in `shows.yaml`.
* **A folder with videos is reported as "never scanned"** — it has no entry in
  `shows.yaml`, so the scanner skips it entirely. This is the failure worth catching:
  the show is fully downloaded and simply never airs. Add the entry (or ask
  `nostalgia import` for a snippet) and rescan.
* **"is not a whole number of X slots"** — a daypart spans a duration that does not
  divide by its family's slot length. Change `family` or the boundaries.
* **"dayparts must ascend"** — reorder the dayparts in the day file.
* **Nothing plays in a browser player** — many need the HLS URL rather than the
  M3U; try `http://<host>:8409/channel/1.m3u8`.
* **`channel/1.m3u8` returns 503** — read `docker compose logs ersatztv`. Two
  causes account for nearly all of them, and neither shows up as a Python error:

  | Log line | Cause |
  |---|---|
  | `unsupported schema version …expected …/0.1.2` | `CHANNEL_VERSION` in `emit.py` is newer than the image supports. |
  | `unknown variant …, expected burn or convert` | an enum value in `channel.json` is not in the schema. |
  | `failed to create the output folder /app/hls/1: Permission denied` | `hls/` is not owned by uid 1000; the `hls-init` service does this — make sure it ran (`docker compose ps -a`). |

### Unplayable files

A file that fails `ffprobe` is recorded in `scan_issues` and excluded from the
pool, so it never airs — but it also silently shrinks a show's rotation. `doctor`
reports it as a `[warn] scan` line.

Move it out of `media/` rather than deleting it, so the gap stays visible and the
file can be re-sourced:

```bash
mkdir -p quarantine
mv "media/shows/<show>/Season NN/<file>" quarantine/<file>.CORRUPT
```

`quarantine/` is gitignored. A truncated copy is not always recoverable: if the
`moov` atom is missing and the `mdat` payload has no H.264 start codes, the bytes
are garbage from an interrupted transfer and the episode must be copied again.
Check with:

```bash
ffprobe -v error -show_entries format=duration -of csv=p=0 <file>
```

`moov atom not found` means the index was never written.
