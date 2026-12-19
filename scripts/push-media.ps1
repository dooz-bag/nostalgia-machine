#Requires -Version 7.0
<#
.SYNOPSIS
    Copy media files or folders from this machine to the Proxmox box.

.DESCRIPTION
    Windows has no rsync, and scp is slow and clumsy for a folder of episodes.
    This builds a tar archive and pipes it straight into `tar -x` on the box:
    one SSH connection, no temporary file on either end, byte-exact.

    The archive is written with .NET's TarWriter rather than Windows' bundled
    bsdtar, which crashes with an access violation on non-ASCII filenames
    (Japanese intensity labels like int_5弱.wav are enough to trigger it).

    Files land in -Dest and are chowned to 1000:1000 to match the rest of the
    library. The default destination is /mnt/media/imports, the staging folder
    the web UI reviews, so nothing goes live until you file it.

    To file a show into the library afterwards, run inside the container:

        docker exec nostalgia-scheduler python -m nostalgia.cli import \
            /app/media/imports/<folder> --show <show-id>

.PARAMETER Path
    Files or folders to send. A folder is sent under its own name, so
    .\Futurama lands as <Dest>/Futurama/...

.PARAMETER As
    Rename the single source on the box. Only valid with one -Path, and only
    for a folder: .\CatDog -As catdog lands as <Dest>/catdog/...

.PARAMETER Dest
    Absolute path on the box. Defaults to /mnt/media/imports.

.PARAMETER Streams
    Parallel ssh connections. A single connection tops out near 19 MB/s on this
    LAN; four measured 58 MB/s. Defaults to 4.

.PARAMETER SshHost
    SSH target. Defaults to root@10.36.191.87.

.PARAMETER Key
    SSH private key. Defaults to ~/.ssh/homelab_ed25519.

.PARAMETER DryRun
    Show what would be sent without connecting.

.EXAMPLE
    .\scripts\push-media.ps1 .\downloads\futurama-s01

.EXAMPLE
    .\scripts\push-media.ps1 .\a.mkv .\b.mkv -Dest '/mnt/media/shows/futurama/Season 01'

.EXAMPLE
    .\scripts\push-media.ps1 '.\CatDog (1998-2005) ...' -As catdog
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0, ValueFromRemainingArguments = $true)]
    [string[]]$Path,

    [string]$As,

    [string]$Dest = '/mnt/media/imports',

    [ValidateRange(1, 16)]
    [int]$Streams = 4,

    [string]$SshHost = 'root@10.36.191.87',

    [string]$Key = (Join-Path $env:USERPROFILE '.ssh\homelab_ed25519'),

    [switch]$DryRun
)

$ErrorActionPreference = 'Stop'

function Format-Bytes([double]$n) {
    if ($n -ge 1GB) { return '{0:N2} GB' -f ($n / 1GB) }
    if ($n -ge 1MB) { return '{0:N1} MB' -f ($n / 1MB) }
    if ($n -ge 1KB) { return '{0:N0} KB' -f ($n / 1KB) }
    return "$n B"
}

if (-not (Test-Path -LiteralPath $Key)) {
    throw "ssh key not found: $Key"
}

# Resolve what we are sending, and how big it is.
$entries = @(
    foreach ($p in $Path) {
        $item = Get-Item -LiteralPath $p
        # DirectoryInfo.DirectoryName is empty for folders and FileInfo.Parent is
        # null for files, so neither property works for both. Split-Path does.
        $parent = Split-Path -Parent $item.FullName
        if ($item.PSIsContainer) {
            $files = @(Get-ChildItem -LiteralPath $item.FullName -Recurse -File)
            [pscustomobject]@{
                Name     = $item.Name
                Parent   = $parent
                Root     = $item.FullName
                Files    = $files.Count
                Bytes    = [double](($files | Measure-Object -Property Length -Sum).Sum)
                Items    = $files
                IsFolder = $true
            }
        }
        else {
            [pscustomobject]@{
                Name     = $item.Name
                Parent   = $parent
                Root     = $item.FullName
                Files    = 1
                Bytes    = [double]$item.Length
                Items    = @($item)
                IsFolder = $false
            }
        }
    }
)

# tar would silently merge two sources with the same leaf name.
$dupes = @($entries | Group-Object Name | Where-Object Count -gt 1)
if ($dupes.Count -gt 0) {
    throw "two sources share a name and would collide on the box: $($dupes.Name -join ', ')"
}

if ($As) {
    if ($entries.Count -ne 1) {
        throw "-As needs exactly one -Path, got $($entries.Count)"
    }
    if (-not $entries[0].IsFolder) {
        throw "-As only renames a folder; a single file keeps its own name"
    }
    if ($As -match '[/\\]') {
        throw "-As must be a bare name, not a path: $As"
    }
    $entries[0].Name = $As
}

$totalFiles = [int](($entries | Measure-Object -Property Files -Sum).Sum)
$totalBytes = [double](($entries | Measure-Object -Property Bytes -Sum).Sum)

Write-Host "sending $totalFiles file(s), $(Format-Bytes $totalBytes) -> ${SshHost}:$Dest"
foreach ($e in $entries) {
    Write-Host ('  {0,-44} {1,6} file(s)  {2}' -f $e.Name, $e.Files, (Format-Bytes $e.Bytes))
}

if ($DryRun) {
    Write-Host 'dry run: nothing sent'
    return
}

# One ssh connection per stream. A single connection tops out around 19 MB/s on
# this LAN regardless of cipher, so the archive is split across several and they
# run at once -- four streams measured 58 MB/s aggregate.
$streams = [Math]::Max(1, [Math]::Min($Streams, $totalFiles))

# Flatten to (source file, archive path) pairs, then deal them round-robin so
# the streams carry roughly equal bytes.
$work = [System.Collections.Generic.List[object]]::new()
foreach ($e in $entries) {
    foreach ($file in $e.Items) {
        # Relative to the source root, then re-rooted under the (possibly
        # renamed) entry name.
        $rel = [IO.Path]::GetRelativePath($e.Root, $file.FullName)
        $entry = if ($e.IsFolder) { "$($e.Name)/$rel" } else { $e.Name }
        $work.Add([pscustomobject]@{
            Source = $file.FullName
            Entry  = ($entry -replace '\\', '/')
            Bytes  = [double]$file.Length
        })
    }
}
$work = @($work | Sort-Object Bytes -Descending)

$buckets = @(for ($i = 0; $i -lt $streams; $i++) { , [System.Collections.Generic.List[object]]::new() })
$load = @(for ($i = 0; $i -lt $streams; $i++) { [double]0 })
foreach ($item in $work) {
    $target = 0
    for ($i = 1; $i -lt $streams; $i++) { if ($load[$i] -lt $load[$target]) { $target = $i } }
    $buckets[$target].Add($item)
    $load[$target] += $item.Bytes
}

$quoted = ($entries | ForEach-Object { "'" + ($_.Name -replace "'", "'\''") + "'" }) -join ' '
$remote = "set -e; mkdir -p '$Dest'; tar -xf - -C '$Dest'; echo PUSH_OK"

# TarWriter writes UTF-8 names correctly and does not crash on them the way
# bsdtar does. It is fed straight into ssh's stdin, so nothing is buffered to
# disk on either end.
$running = @()
foreach ($bucket in $buckets) {
    if ($bucket.Count -eq 0) { continue }

    $psi = [Diagnostics.ProcessStartInfo]::new('ssh')
    foreach ($a in @('-i', $Key, $SshHost, $remote)) { $psi.ArgumentList.Add($a) }
    $psi.RedirectStandardInput = $true
    $psi.RedirectStandardOutput = $true
    $psi.RedirectStandardError = $true
    $psi.UseShellExecute = $false

    $proc = [Diagnostics.Process]::Start($psi)
    $running += [pscustomobject]@{
        Process = $proc
        Stdout  = $proc.StandardOutput.ReadToEndAsync()
        Stderr  = $proc.StandardError.ReadToEndAsync()
        Bucket  = $bucket
    }

    $writer = [System.Formats.Tar.TarWriter]::new($proc.StandardInput.BaseStream, $false)
    try {
        foreach ($item in $bucket) { $writer.WriteEntry($item.Source, $item.Entry) }
    }
    finally {
        # TarWriter disposes the stream it was handed, which closes ssh's stdin
        # and lets the remote tar see EOF.
        $writer.Dispose()
    }
}

$failed = @()
foreach ($r in $running) {
    $r.Process.WaitForExit()
    if ($r.Process.ExitCode -ne 0) {
        $failed += [pscustomobject]@{
            Exit   = $r.Process.ExitCode
            Stderr = $r.Stderr.Result.Trim()
        }
    }
}
if ($failed.Count -gt 0) {
    foreach ($f in $failed) {
        if ($f.Stderr) { Write-Host $f.Stderr }
    }
    throw "transfer failed on $($failed.Count) of $($running.Count) stream(s)"
}

# chown once, after every stream has finished, so no stream races another's
# directory creation.
$chown = "chown -R 1000:1000 $quoted"
& ssh -i $Key $SshHost "cd '$Dest' && $chown"
if ($LASTEXITCODE -ne 0) {
    throw "transfer succeeded but chown failed (ssh exit $LASTEXITCODE)"
}

# Confirm the box sees the same number of files we sent. Kept on one line so
# there is no CRLF to leak into bash. PowerShell appends a newline to piped
# stdin, so the line ends with a comment to swallow the stray CR.
$verify = "cd '$Dest' && for n in $quoted; do printf '%s\t' `"`$n`"; find `"`$n`" -type f | wc -l; done #"

$remoteCounts = @{}
foreach ($line in ($verify | & ssh -i $Key $SshHost 'bash -s')) {
    $name, $count = $line -split "`t", 2
    if ($name -and $count) { $remoteCounts[$name.Trim()] = [int]$count.Trim() }
}

$mismatch = @()
foreach ($e in $entries) {
    $seen = $remoteCounts[$e.Name]
    if ($null -eq $seen) {
        $mismatch += "$($e.Name): missing on the box"
    }
    elseif ($seen -ne $e.Files) {
        $mismatch += "$($e.Name): sent $($e.Files) file(s), box has $seen"
    }
}

if ($mismatch.Count -gt 0) {
    $mismatch | ForEach-Object { Write-Warning $_ }
    throw 'transfer completed but the file counts do not match'
}

Write-Host "done: $totalFiles file(s) in ${SshHost}:$Dest"
