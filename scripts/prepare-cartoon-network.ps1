<#
.SYNOPSIS
    Prepare the Cartoon Network channel's media: bumps, commercials and logo.

.DESCRIPTION
    Orchestrates the Internet Archive imports for the Cartoon Network channel:

      1. CN City master (`cartoonnetworkcity`) -> media/channels/cartoon-network/bumps
      2. Show-specific CN City collections for gaps
      3. Powerhouse / YES! / Noods compilations -> import-bump-compilation.ps1
      4. CN commercial breaks 1998-2010 -> import-breaks.ps1 -Dest ...
      5. Download the CN logo PNG to config/channels/cartoon-network/cn-logo.png
      6. Scan, doctor and emit the channel

    Run with -DryRun first to see what would be fetched. Nothing is downloaded
    from anywhere except archive.org and Wikimedia Commons.

.PARAMETER SkipBumps
    Do not import bumps.

.PARAMETER SkipCommercials
    Do not import commercials.

.PARAMETER SkipLogo
    Do not download the logo.

.PARAMETER DryRun
    Print what would happen; download and encode nothing.

.EXAMPLE
    .\scripts\prepare-cartoon-network.ps1 -DryRun

.EXAMPLE
    .\scripts\prepare-cartoon-network.ps1
#>
[CmdletBinding()]
param(
    [switch]$SkipBumps,
    [switch]$SkipCommercials,
    [switch]$SkipLogo,
    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest

$root = Split-Path -Parent $PSScriptRoot
# The media tree can live outside the repo (MEDIA_DIR in .env, e.g. /mnt/media
# on the Proxmox host). Fall back to the repo's own media/ when it is unset.
$mediaRoot = if ($env:MEDIA_DIR) { $env:MEDIA_DIR } else { Join-Path $root 'media' }
$bumpsDest = Join-Path $mediaRoot 'channels/cartoon-network/bumps'
$adsDest = Join-Path $mediaRoot 'channels/cartoon-network/commercials'
$logoPath = Join-Path $root 'config/channels/cartoon-network/cn-logo.png'
$work = Join-Path ([System.IO.Path]::GetTempPath()) 'nostalgia-cn'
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

# -- 1. CN City master ------------------------------------------------------

if (-not $SkipBumps) {
    Invoke-Step 'CN City master (cartoonnetworkcity)' {
        $dir = Join-Path $work 'cn-city'
        Get-ArchiveFile -Identifier 'cartoonnetworkcity' -TargetDir $dir
        & (Join-Path $PSScriptRoot 'import-bumps.ps1') -Source $dir -Dest $bumpsDest -Era 2004 -EraTo 2007
    }

    # Show-specific CN City collections fill gaps the master's filenames miss.
    $showCollections = @(
        @{ Id = 'cn-city-bumpers-ed-edd-n-eddy-2004-07'; Show = 'ed-edd-n-eddy' },
        @{ Id = 'cn-city-bumpers-the-powerpuff-girls-2004-07'; Show = 'the-powerpuff-girls' },
        @{ Id = 'cn-city-bumpers-courage-the-cowardly-dog-2004-07'; Show = 'courage-the-cowardly-dog' },
        @{ Id = 'cn-city-bumpers-dexters-laboratory-2004-07'; Show = 'dexters-laboratory' },
        @{ Id = 'cn-city-bumpers-codename-kids-next-door-2004-07'; Show = 'codename-kids-next-door' },
        @{ Id = 'cn-city-bumpers-the-grim-adventures-of-billy-mandy-2004-07'; Show = 'the-grim-adventures-of-billy-and-mandy' },
        @{ Id = 'cn-city-bumpers-teen-titans-2004-07'; Show = 'teen-titans' },
        @{ Id = 'cn-city-bumpers-fosters-home-for-imaginary-friends-2004-07'; Show = 'fosters-home-for-imaginary-friends' },
        @{ Id = 'cn-city-bumpers-camp-lazlo-2004-07'; Show = 'camp-lazlo' },
        @{ Id = 'cn-city-bumpers-ben-10-2005-07'; Show = 'ben-10' },
        @{ Id = 'cn-city-bumpers-hi-hi-puffy-amiyumi-2004-07'; Show = 'hi-hi-puffy-amiyumi' },
        @{ Id = 'cn-city-bumpers-my-gym-partners-a-monkey-2005-07'; Show = 'my-gym-partners-a-monkey' },
        @{ Id = 'cn-city-bumpers-the-life-and-times-of-juniper-lee-2004-07'; Show = 'the-life-and-times-of-juniper-lee' },
        @{ Id = 'cn-city-bumpers-scooby-doo-2004-07'; Show = 'scooby-doo' },
        @{ Id = 'cn-city-bumpers-tom-and-jerry-2004-07'; Show = 'tom-and-jerry' },
        @{ Id = 'cn-city-bumpers-duck-dodgers-2004-07'; Show = 'duck-dodgers' },
        @{ Id = 'cn-city-bumpers-justice-league-2004-07'; Show = 'justice-league' }
    )
    foreach ($entry in $showCollections) {
        Invoke-Step "CN City: $($entry.Show)" {
            $dir = Join-Path $work ("cn-city-" + $entry.Show)
            Get-ArchiveFile -Identifier $entry.Id -TargetDir $dir
            & (Join-Path $PSScriptRoot 'import-bumps.ps1') -Source $dir -Dest $bumpsDest -Show $entry.Show -Era 2004 -EraTo 2007
        }
    }

    # Themed CN City collections have no show in their filenames, so they land in
    # neutral/ as era-appropriate generic cards.
    $themedCollections = @(
        'cn-city-bumpers-miscellaneous-2004-07',
        'cn-city-bumpers-christmas-themed-2004-07',
        'cn-city-bumpers-halloween-themed-2004-07',
        'cn-city-bumpers-summer-themed-2004-07',
        'cn-city-bumpers-easter-themed-2004-07'
    )
    foreach ($id in $themedCollections) {
        Invoke-Step "CN City themed: $id" {
            $dir = Join-Path $work ("cn-city-" + ($id -replace '[^a-zA-Z0-9]', '-'))
            Get-ArchiveFile -Identifier $id -TargetDir $dir
            & (Join-Path $PSScriptRoot 'import-bumps.ps1') -Source $dir -Dest $bumpsDest -Era 2004 -EraTo 2007
        }
    }

    # Powerhouse / YES! / Noods compilations are split by scene detection.
    $compilations = @(
        @{ Id = 'cartoon-network-2003-powerhouse-bumpers'; Era = 2003 },
        @{ Id = 'cartoon-network-powerhouse-1998-2004-next-bumpers-collection.'; Era = 2002 },
        @{ Id = 'cartoon-network-new-millennium-bumpers-powerhouse-era-super-compilation'; Era = 2000 },
        @{ Id = 'cartoon-network-yes-2006-2007-now-then-bumpers-collection.-bonus-next-bumpers'; Era = 2006 },
        @{ Id = 'cartoon-network-yes-ultimate-bumper-compilation-red-background-reupload'; Era = 2006 },
        @{ Id = 'CNNoodsClips20082010'; Era = 2008 },
        @{ Id = 'compilaciondenoodsdecartoonnetworkamericanodel2008al2010'; Era = 2008 },
        @{ Id = 'rare_cn_noodsbumpers_2010'; Era = 2010 },
        @{ Id = 'short-rare-cn-nood-next-bump-compilation'; Era = 2008 },
        # 1998-2001 promo/bumper screen recordings fill the earliest years.
        @{ Id = 'cartoon-network-promos-bumpers-from-november-17th-18th-1998'; Era = 1998 },
        @{ Id = 'cartoon-network-bumpers-from-december-27th-1999'; Era = 1999 },
        @{ Id = 'cartoon-network-promos-bumpers-from-july-12th-2000'; Era = 2000 },
        @{ Id = 'cartoon-network-promos-bumpers-from-november-15th-2001'; Era = 2001 }
    )
    foreach ($entry in $compilations) {
        Invoke-Step "Compilation: $($entry.Id)" {
            $dir = Join-Path $work ("comp-" + ($entry.Id -replace '[^a-zA-Z0-9]', '-'))
            Get-ArchiveFile -Identifier $entry.Id -TargetDir $dir
            & (Join-Path $PSScriptRoot 'import-bump-compilation.ps1') -Source $dir -Dest $bumpsDest -Era $entry.Era
        }
    }
}

# -- 2. CN commercial breaks 1998-2010 --------------------------------------

if (-not $SkipCommercials) {
    $breaks = @(
        @{ Id = 'cartoon-network-commercials-october-31-1998'; Year = 1998 },
        @{ Id = '1999-summer-banana-splits-tape-a.-converted'; Year = 1999 },
        @{ Id = '2000-cartoon-network-promo-break-26'; Year = 2000 },
        @{ Id = '2000-cartoon-network-promo-break-54'; Year = 2000 },
        @{ Id = '2000-cartoon-network-promo-break-61'; Year = 2000 },
        @{ Id = '2000-cartoon-network-promo-break-66'; Year = 2000 },
        @{ Id = 'capture-a-2398'; Year = 2001 },
        @{ Id = 'capture-a-2430'; Year = 2001 },
        @{ Id = 'capture-a-2433'; Year = 2001 },
        @{ Id = 'cartoon-network-promos-bumpers-from-april-21st-2002'; Year = 2002 },
        @{ Id = 'cartoon-network-promos-bumpers-from-january-1st-2002'; Year = 2002 },
        @{ Id = 'cartoon-network-promos-bumpers-from-october-3rd-2002'; Year = 2002 },
        @{ Id = 'cartoon-network-promos-bumpers-from-september-25th-2002'; Year = 2002 },
        @{ Id = 'cartoon-network-promos-bumpers-from-january-12th-2003'; Year = 2003 },
        @{ Id = 'kids-wb-and-cartoon-network-november-2003'; Year = 2003 },
        @{ Id = 'commercials-2004-01-cartoon-network'; Year = 2004 },
        @{ Id = 'cn-february-march-2004'; Year = 2004 },
        @{ Id = 'cartoon-network-commercial-break-february-4-2005-2'; Year = 2005 },
        @{ Id = 'cartoon-network-commercial-break-march-6th-2005'; Year = 2005 },
        @{ Id = 'cn-commercial-breaks-september-16th-23rd-2005'; Year = 2005 },
        @{ Id = 'cartoon-network-and-nickelodeon-commercial-breaks-december-11-13-2005'; Year = 2005 },
        @{ Id = 'cartoon-network-commercial-breaks-2-3-2006'; Year = 2006 },
        @{ Id = 'cartoon-network-commercial-breaks-august-7-2006'; Year = 2006 },
        @{ Id = 'cartoon-network-ad-break-march-25th-2006-part-1'; Year = 2006 },
        @{ Id = 'cartoon-network-promos-commercials-and-bumpers-from-february-4-2006'; Year = 2006 },
        @{ Id = 'cn-commercial-break-june-23rd-2007'; Year = 2007 },
        @{ Id = 'cn-commercial-break-may-28th-2007'; Year = 2007 },
        @{ Id = 'cartoon-network-commercial-break-november-3rd-2007-480p'; Year = 2007 },
        @{ Id = 'cartoon-network-pokemon-commercial-breaks-2007'; Year = 2007 },
        @{ Id = 'july-6th-2007-cartoon-network-promos-commercials-time-stamps-in-description'; Year = 2007 },
        @{ Id = 'cartoon-network-movie-madness-commercials-breaks-march-2008'; Year = 2008 },
        @{ Id = 'cartoon-network-commercial-breaks-8-18-2008'; Year = 2008 },
        @{ Id = 'xiao-ying-video-1698149067999'; Year = 2008 },
        @{ Id = 'november-10-2009-cartoon-network-commercials'; Year = 2009 },
        @{ Id = '0-1500-cartoon-network-commercials-february-16-2009-pikachusidents-day-marathon'; Year = 2009 },
        @{ Id = 'cartoon-network-commercials-march-26-2010'; Year = 2010 },
        @{ Id = 'cartoon-network-commercial-breaks-march-17-18-2010'; Year = 2010 },
        @{ Id = 'cartoon-network-partial-commercial-breaks-june-10-2010'; Year = 2010 }
    )
    foreach ($entry in $breaks) {
        Invoke-Step "Commercials: $($entry.Id) ($($entry.Year))" {
            & (Join-Path $PSScriptRoot 'import-breaks.ps1') -Id $entry.Id -Year $entry.Year -Dest $adsDest
        }
    }
}

# -- 3. logo ----------------------------------------------------------------

if (-not $SkipLogo) {
    Invoke-Step 'Cartoon Network logo' {
        if (Test-Path $logoPath) {
            Write-Host '   already have cn-logo.png' -ForegroundColor DarkGray
        } else {
            $url = 'https://upload.wikimedia.org/wikipedia/commons/thumb/8/8e/Cartoon_Network_logo_%282004-2010%29.svg/500px-Cartoon_Network_logo_%282004-2010%29.svg.png'
            Invoke-WebRequest -Uri $url -OutFile $logoPath -UseBasicParsing -TimeoutSec 60
            Write-Host '   downloaded cn-logo.png' -ForegroundColor Green
        }
    }
}

Write-Host "`n--- done ---" -ForegroundColor Cyan
if ($DryRun) {
    Write-Host 'This was a dry run. Re-run without -DryRun to fetch and import.'
} else {
    Write-Host 'next: .\run.ps1 scan --channel cartoon-network' -ForegroundColor Green
    Write-Host '      .\run.ps1 doctor --channel cartoon-network' -ForegroundColor Green
    Write-Host '      .\run.ps1 emit --channel cartoon-network' -ForegroundColor Green
}
