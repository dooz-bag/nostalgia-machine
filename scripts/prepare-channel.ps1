<#
.SYNOPSIS
    Prepare any channel's media from its manifest: bumps, commercials and logo.

.DESCRIPTION
    One orchestrator for every channel. The per-channel data lives in
    `scripts/channels/<id>.json`:

      {
        "id": "cartoon-network",
        "name": "Cartoon Network",
        "logo": { "path": "...", "url": "..." },
        "bumps": {
          "master": { "id": "...", "era": 2004, "era_to": 2007 },
          "shows": [ { "id": "...", "show": "ed-edd-n-eddy" } ],
          "themed": [ "..." ],
          "compilations": [ { "id": "...", "era": 2003 } ]
        },
        "breaks": [ { "id": "...", "year": 1998 } ]
      }

    Adding a channel is therefore a manifest plus a config folder, not a new
    script. The import scripts are called with `-Channel <id>`, so their
    destination follows the channel's media folder automatically.

    Run with -DryRun first to see what would be fetched. Nothing is downloaded
    from anywhere except archive.org and Wikimedia Commons.

.PARAMETER Channel
    Channel id from `config/channels.yaml`; also the manifest name.

.PARAMETER SkipBumps
    Do not import bumps.

.PARAMETER SkipCommercials
    Do not import commercials.

.PARAMETER SkipLogo
    Do not download the logo.

.PARAMETER DryRun
    Print what would happen; download and encode nothing.

.EXAMPLE
    .\scripts\prepare-channel.ps1 -Channel cartoon-network -DryRun

.EXAMPLE
    .\scripts\prepare-channel.ps1 -Channel cartoon-network
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Channel,

    [switch]$SkipBumps,
    [switch]$SkipCommercials,
    [switch]$SkipLogo,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$root = Split-Path -Parent $PSScriptRoot
$manifestPath = Join-Path $PSScriptRoot "channels/$Channel.json"
if (-not (Test-Path $manifestPath)) {
    throw "no manifest for channel '$Channel' at $manifestPath"
}
$manifest = Get-Content -Raw -Path $manifestPath | ConvertFrom-Json

$work = Join-Path ([System.IO.Path]::GetTempPath()) "nostalgia-$Channel"
New-Item -ItemType Directory -Force -Path $work | Out-Null

function Invoke-Step {
    param([string]$Label, [scriptblock]$Action)
    Write-Host "`n== $Label" -ForegroundColor Cyan
    if ($DryRun) {
        Write-Host '   (dry run) would run' -ForegroundColor Yellow
        return
    }
    & $Action
}

function Get-ArchiveFile {
    param([string]$Identifier, [string]$TargetDir)
    $metadata = Invoke-RestMethod -Uri "https://archive.org/metadata/$Identifier" -TimeoutSec 60
    $videos = @($metadata.files | Where-Object {
        $_.name -match '\.(mp4|mkv|webm|avi|m4v|mpg|mpeg|ogv)$' -and
        [int64]$_.size -gt 200KB -and
        # Archive.org keeps a re-encoded `.ia.mp4` next to every original; the
        # original is already in the same item, so importing both doubles the
        # library with identical cards.
        $_.name -notmatch '\.ia\.mp4$'
    })
    if ($videos.Count -eq 0) { Write-Warning "   no video file in $Identifier"; return }

    # Items often hold the same video as .mp4 and .webm/.ogv. Keep one per base
    # title, preferring mp4 (smaller, plays everywhere).
    $byTitle = @{}
    foreach ($v in $videos) {
        $base = ($v.name -replace '\.[^.]+$', '')
        $rank = if ($v.name -match '\.mp4$') { 0 } elseif ($v.name -match '\.(mkv|m4v)$') { 1 } else { 2 }
        if (-not $byTitle.ContainsKey($base) -or $rank -lt $byTitle[$base].Rank) {
            $byTitle[$base] = [pscustomobject]@{ File = $v; Rank = $rank }
        }
    }
    $files = @($byTitle.Values | ForEach-Object { $_.File } | Sort-Object name)
    New-Item -ItemType Directory -Force -Path $TargetDir | Out-Null

    # archive.org throttles a single connection to ~0.3 MB/s; aria2c with 16
    # connections measured ~4 MB/s. Fall back to curl when aria2c is absent.
    $aria = Get-Command aria2c -ErrorAction SilentlyContinue
    foreach ($file in $files) {
        $target = Join-Path $TargetDir $file.name
        if (Test-Path $target) { Write-Host "   already have $($file.name)" -ForegroundColor DarkGray; continue }
        $url = "https://archive.org/download/$Identifier/$([uri]::EscapeDataString($file.name))"
        Write-Host "   downloading $($file.name) ($([math]::Round([int64]$file.size / 1MB, 1)) MB)" -ForegroundColor DarkGray
        if ($aria) {
            & $aria.Source -q -x 16 -s 16 -k 1M --retry-wait 2 --max-tries 5 `
                --auto-file-renaming=false --allow-overwrite=true `
                -d $TargetDir -o $file.name $url
            if ($LASTEXITCODE -ne 0) {
                Write-Warning "   aria2c failed for $($file.name); falling back to curl"
                & curl -s -L --retry 2 --retry-delay 2 --max-time 3600 -o $target $url
            }
        }
        else {
            & curl -s -L --retry 2 --retry-delay 2 --max-time 3600 -o $target $url
        }
    }
}

# -- 1. bumps ---------------------------------------------------------------

if (-not $SkipBumps -and $manifest.bumps) {
    $bumps = $manifest.bumps

    if ($bumps.master) {
        Invoke-Step "Master collection ($($bumps.master.id))" {
            $dir = Join-Path $work 'master'
            Get-ArchiveFile -Identifier $bumps.master.id -TargetDir $dir
            & (Join-Path $PSScriptRoot 'import-bumps.ps1') -Source $dir -Channel $Channel `
                -Era $bumps.master.era -EraTo $bumps.master.era_to
        }
    }

    foreach ($entry in @($bumps.shows)) {
        Invoke-Step "Show collection: $($entry.show)" {
            $dir = Join-Path $work ("show-" + $entry.show)
            Get-ArchiveFile -Identifier $entry.id -TargetDir $dir
            & (Join-Path $PSScriptRoot 'import-bumps.ps1') -Source $dir -Channel $Channel `
                -Show $entry.show -Era $bumps.master.era -EraTo $bumps.master.era_to
        }
    }

    foreach ($id in @($bumps.themed)) {
        Invoke-Step "Themed collection: $id" {
            $dir = Join-Path $work ("themed-" + ($id -replace '[^a-zA-Z0-9]', '-'))
            Get-ArchiveFile -Identifier $id -TargetDir $dir
            & (Join-Path $PSScriptRoot 'import-bumps.ps1') -Source $dir -Channel $Channel `
                -Era $bumps.master.era -EraTo $bumps.master.era_to
        }
    }

    foreach ($entry in @($bumps.compilations)) {
        Invoke-Step "Compilation: $($entry.id)" {
            $dir = Join-Path $work ("comp-" + ($entry.id -replace '[^a-zA-Z0-9]', '-'))
            Get-ArchiveFile -Identifier $entry.id -TargetDir $dir
            & (Join-Path $PSScriptRoot 'import-bump-compilation.ps1') -Source $dir -Channel $Channel -Era $entry.era
        }
    }
}

# -- 2. commercial breaks ---------------------------------------------------

if (-not $SkipCommercials -and $manifest.breaks) {
    foreach ($entry in @($manifest.breaks)) {
        Invoke-Step "Commercials: $($entry.id) ($($entry.year))" {
            & (Join-Path $PSScriptRoot 'import-breaks.ps1') -Id $entry.id -Year $entry.year -Channel $Channel
        }
    }
}

# -- 3. logo ----------------------------------------------------------------

if (-not $SkipLogo -and $manifest.logo) {
    Invoke-Step "$($manifest.name) logo" {
        $logoPath = Join-Path $root $manifest.logo.path
        if (Test-Path $logoPath) {
            Write-Host "   already have $(Split-Path -Leaf $logoPath)" -ForegroundColor DarkGray
        } else {
            Invoke-WebRequest -Uri $manifest.logo.url -OutFile $logoPath -UseBasicParsing -TimeoutSec 60
            Write-Host "   downloaded $(Split-Path -Leaf $logoPath)" -ForegroundColor Green
        }
    }
}

Write-Host "`n--- done ---" -ForegroundColor Cyan
if ($DryRun) {
    Write-Host 'This was a dry run. Re-run without -DryRun to fetch and import.'
} else {
    Write-Host 'next: .\run.ps1 scan' -ForegroundColor Green
    Write-Host '      .\run.ps1 doctor' -ForegroundColor Green
    Write-Host '      .\run.ps1 emit' -ForegroundColor Green
}
