<#
.SYNOPSIS
    Split a downloaded bump compilation into individual cards and file them by show.

.DESCRIPTION
    The Cartoon Network Powerhouse, YES! and Noods eras survive mostly as long
    compilations rather than pre-segmented cards. This script bridges the two:

      1. take a folder of compilations (or one file)
      2. find scene cuts with ffmpeg
      3. keep clips between -MinSeconds and -MaxSeconds
      4. write them to <Dest>/<show-or-neutral>/ with a sidecar carrying era

    The show is taken from the filename tokens (the same roster as
    import-bumps.ps1) unless -Show forces one for the whole import.

.PARAMETER Source
    A folder of compilation videos, or a single video file.

.PARAMETER Dest
    Destination root. Defaults to media\channels\cartoon-network\bumps.

.PARAMETER Show
    Force one show id for every clip (e.g. ed-edd-n-eddy). Default: match tokens.

.PARAMETER Era
    Era year written to each sidecar. Default: read from the filename, else 2002.

.PARAMETER EraTo
    Optional end year for the sidecar's era_to.

.PARAMETER MinSeconds / MaxSeconds
    Clip length window. Bump cards are 3-30 seconds.

.PARAMETER SceneThreshold
    ffmpeg scene-change threshold. Lower finds more cuts.

.PARAMETER DryRun
    Report what would be written; touch nothing.

.EXAMPLE
    .\scripts\import-bump-compilation.ps1 -Source D:\downloads\powerhouse -Era 2002

.EXAMPLE
    .\scripts\import-bump-compilation.ps1 -Source D:\downloads\yes.mp4 -Show teen-titans -Era 2006
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)]
    [string]$Source,

    [string]$Dest = '',
    [string]$Channel = '',
    [string]$Show = '',
    [int]$Era = 0,
    [int]$EraTo = 0,
    [int]$MinSeconds = 3,
    [int]$MaxSeconds = 30,
    [double]$SceneThreshold = 0.32,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

function Resolve-Tool {
    param([string]$Name)
    $found = Get-Command $Name -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    $env:PATH = [Environment]::GetEnvironmentVariable('PATH', 'Machine') + ';' +
                [Environment]::GetEnvironmentVariable('PATH', 'User')
    $found = Get-Command $Name -ErrorAction SilentlyContinue
    if ($found) { return $found.Source }
    throw "$Name not found on PATH. Install ffmpeg: winget install Gyan.FFmpeg"
}

$ffmpeg = Resolve-Tool 'ffmpeg'
$ffprobe = Resolve-Tool 'ffprobe'
$root = Split-Path -Parent $PSScriptRoot
if (-not $Dest) {
    # Default follows the channel: the root channel keeps media/bumps, a
    # secondary channel gets media/channels/<id>/bumps.
    $Dest = if ($Channel) { "media/channels/$Channel/bumps" } else { 'media/bumps' }
}
if (-not [System.IO.Path]::IsPathRooted($Dest)) {
    $mediaRoot = if ($env:MEDIA_DIR) { $env:MEDIA_DIR } else { Join-Path $root 'media' }
    $Dest = Join-Path $mediaRoot ($Dest -replace '^media[\\/]', '')
}

if (-not (Test-Path $Source)) { throw "source not found: $Source" }

$roster = [ordered]@{
    'ed-edd-n-eddy'          = @('DBEDD', 'IDEDD', 'EBEDD', 'EDEDD', 'OPENEDD', 'OPEDD', 'EEE')
    'hi-hi-puffy-amiyumi'    = @('AMYUMI', 'HIHIPUFFY', 'PUFFYAMIYUMI')
    'the-powerpuff-girls'    = @('DBPPG', 'PPG', 'POWERPUFF', 'PUFFY', 'PUFY')
    'courage-the-cowardly-dog' = @('COURAGE')
    'dexters-laboratory'     = @('DBDEX', 'EBDEX', 'EBUMPDEX', 'IDDEX', 'OPDEX', 'DEXTER')
    'codename-kids-next-door' = @('DBKND', 'KND', 'KIDSNEXTDOOR')
    'the-grim-adventures-of-billy-and-mandy' = @('BILLY', 'DBUMPBILL', 'EBBIL', 'EBUMPBILL', 'IDBILL', 'OPENERBILL', 'GRIM')
    'teen-titans'            = @('DBTEEN', 'EBTEEN', 'EB05TEEN', 'IDTEEN', 'OPENTEEN', 'TEENTITANS')
    'fosters-home-for-imaginary-friends' = @('FOSTER', 'FOST2', 'FOSTDB')
    'camp-lazlo'             = @('LAZLO')
    'ben-10'                 = @('BEN10')
    'my-gym-partners-a-monkey' = @('MYGYM', 'GYMPARTNER')
    'the-life-and-times-of-juniper-lee' = @('JUNIPER')
    'scooby-doo'             = @('SCOO', 'SCOOBY', 'DBSCO', 'DBUMPSCO')
    'tom-and-jerry'          = @('DBTOM', 'DBUMPTOM', 'EBTOM', 'EB07TOM', 'IDTOM', 'OPENTOM', 'TOMANDJERRY')
    'duck-dodgers'           = @('DBDUC', 'DBUMPDUC', 'EBDUC', 'EBUMPDUC', 'IDDUC', 'ID03DUC', 'OPDUCK', 'DUCKDODGERS')
    'justice-league'         = @('DBJUST', 'EBJUST', 'EBUMPJUST', 'IDJUST', 'JUSTICELEAGUE')
    'mucha-lucha'            = @('DBMXLR', 'DBUMPMXLR', 'EBMXLR', 'EB03MXLR', 'ID02MXLS', 'ID03MXLS', 'OPENMXLR', 'MUCHALUCHA')
    'cow-and-chicken'        = @('DBCOW', 'DBUMPCOW', 'EBCOW', 'EB03COW', 'EBUMPCOW', 'IDCOW', 'OPENERCOW', 'COWANDCHICKEN')
}

function Get-Subject {
    param([string]$Name)
    if ($Show) { return $Show }
    $norm = ($Name.ToUpperInvariant() -replace '[^A-Z0-9]', '')
    foreach ($showId in $roster.Keys) {
        foreach ($token in $roster[$showId]) {
            if ($norm.Contains($token)) { return $showId }
        }
    }
    return 'neutral'
}

function Get-EraFromName {
    param([string]$Name)
    if ($Era -gt 0) { return $Era }
    if ($Name -match '\b(19[5-9]\d|20[0-4]\d)\b') { return [int]$Matches[1] }
    return 2002
}

function Get-Position {
    param([string]$Name)
    $upper = $Name.ToUpperInvariant()
    if ($upper -match '(^|[^A-Z])AFTER([^A-Z]|$)') { return 'AFTER' }
    if ($upper -match '(^|[^A-Z])INTO([^A-Z]|$)') { return 'INTO' }
    if ($upper -match '(^|[^A-Z])NEXT([^A-Z]|$)') { return 'NEXT' }
    if ($upper -match '(^|[^A-Z])OUT([^A-Z]|$)') { return 'OUT' }
    if ($upper -match '(^|[^A-Z])RETURN([^A-Z]|$)') { return 'OUT' }
    return $null
}

function Write-Sidecar {
    param([string]$MediaPath, [string]$Subject, [string]$Position, [int]$EraYear, [int]$EraEnd)
    $payload = [ordered]@{
        confidence = 1.0
        confirmed  = $true
        source     = 'import'
    }
    if ($Subject -and $Subject -ne 'neutral') { $payload.subject = $Subject }
    if ($Position) { $payload.position = $Position }
    $payload.era = $EraYear
    $payload.era_to = if ($EraEnd -gt 0) { $EraEnd } else { $EraYear }
    $json = $payload | ConvertTo-Json
    Set-Content -Path "$MediaPath.tags.json" -Value $json -Encoding utf8
}

function Get-ProbeDuration {
    param([string]$Path)
    $value = & $ffprobe -v error -show_entries format=duration -of default=noprint_wrappers=1:nokey=1 $Path 2>&1
    $parsed = 0.0
    if ([double]::TryParse("$value".Trim(), [ref]$parsed)) { return $parsed }
    return 0.0
}

function Get-SceneCuts {
    param([string]$Path, [double]$Duration)
    $log = & $ffmpeg -hide_banner -nostdin -i $Path -filter:v "select='gt(scene\,$SceneThreshold)',showinfo" -an -f null - 2>&1
    $cuts = [System.Collections.Generic.List[double]]::new()
    $cuts.Add(0.0)
    foreach ($line in $log) {
        if ($line -match 'pts_time:([0-9]+\.?[0-9]*)') {
            $t = [double]$Matches[1]
            if ($t -gt 0.05 -and $t -lt ($Duration - 0.05)) { $cuts.Add($t) }
        }
    }
    $sorted = $cuts | Sort-Object -Unique
    $result = [System.Collections.Generic.List[double]]::new()
    foreach ($t in $sorted) { $result.Add($t) }
    return , $result
}

function Split-Compilation {
    param([string]$Path, [string]$Subject, [int]$EraYear, [int]$EraEnd)
    $duration = Get-ProbeDuration $Path
    if ($duration -le 0) { Write-Warning "   cannot probe $Path"; return 0 }
    $cuts = Get-SceneCuts -Path $Path -Duration $duration
    $targetDir = Join-Path $Dest $Subject
    if (-not $DryRun) { New-Item -ItemType Directory -Force -Path $targetDir | Out-Null }
    $slug = ($Path | Split-Path -Leaf) -replace '\.[^.]+$', ''
    $slug = ($slug -replace '[^a-zA-Z0-9\-_]', '-').ToLower()
    $kept = 0
    $index = 0
    for ($i = 0; $i -lt ($cuts.Count - 1); $i++) {
        $start = $cuts[$i]
        $length = $cuts[$i + 1] - $start
        if ($length -lt $MinSeconds -or $length -gt $MaxSeconds) { continue }
        $index++
        $target = Join-Path $targetDir ('{0}-{1:d3}.mp4' -f $slug, $index)
        if (Test-Path $target) { $kept++; continue }
        if ($DryRun) { $kept++; continue }
        & $ffmpeg -hide_banner -nostdin -loglevel error -ss ('{0:F3}' -f $start) `
            -t ('{0:F3}' -f $length) -i $Path `
            -c:v libx264 -preset veryfast -crf 20 -c:a aac -b:a 128k `
            -movflags +faststart $target
        if ($LASTEXITCODE -eq 0 -and (Test-Path $target)) {
            Write-Sidecar -MediaPath $target -Subject $Subject `
                -Position (Get-Position -Name $target) -EraYear $EraYear -EraEnd $EraEnd
            $kept++
        }
    }
    return $kept
}

$files = @()
if (Test-Path $Source -PathType Container) {
    $files = @(Get-ChildItem -Path $Source -Recurse -File |
        Where-Object {
            $_.Extension -match '^\.(mp4|mkv|webm|avi|m4v|mpg|mpeg|ogv)$' -and
            # Archive.org keeps a re-encoded `.ia.mp4` next to the original; the
            # original is already in the same folder, so splitting both would
            # duplicate every clip.
            $_.Name -notmatch '\.ia\.mp4$'
        } |
        Sort-Object Name)
} else {
    $files = @(Get-Item $Source)
}
if ($files.Count -eq 0) { throw "no video files under $Source" }

Write-Host "source : $Source" -ForegroundColor Cyan
Write-Host "dest   : $Dest" -ForegroundColor Cyan
Write-Host "files  : $($files.Count)" -ForegroundColor Cyan

$total = 0
foreach ($file in $files) {
    $subject = Get-Subject -Name $file.BaseName
    $eraYear = Get-EraFromName -Name $file.BaseName
    Write-Host "`n== $($file.Name) -> $subject (era $eraYear)" -ForegroundColor Cyan
    $total += Split-Compilation -Path $file.FullName -Subject $subject -EraYear $eraYear -EraEnd $EraTo
}

Write-Host "`n--- done ---" -ForegroundColor Cyan
Write-Host "clips written: $total"
if ($total -gt 0) {
    Write-Host 'next: .\run.ps1 scan' -ForegroundColor Green
}
