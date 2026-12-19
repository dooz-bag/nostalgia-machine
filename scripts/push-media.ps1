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

.PARAMETER Dest
    Absolute path on the box. Defaults to /mnt/media/imports.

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
#>
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0, ValueFromRemainingArguments = $true)]
    [string[]]$Path,

    [string]$Dest = '/mnt/media/imports',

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
                Name   = $item.Name
                Parent = $parent
                Files  = $files.Count
                Bytes  = [double](($files | Measure-Object -Property Length -Sum).Sum)
                Items  = $files
            }
        }
        else {
            [pscustomobject]@{
                Name   = $item.Name
                Parent = $parent
                Files  = 1
                Bytes  = [double]$item.Length
                Items  = @($item)
            }
        }
    }
)

# tar would silently merge two sources with the same leaf name.
$dupes = @($entries | Group-Object Name | Where-Object Count -gt 1)
if ($dupes.Count -gt 0) {
    throw "two sources share a name and would collide on the box: $($dupes.Name -join ', ')"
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

# Build the archive in a temp file. TarWriter writes UTF-8 names correctly and
# does not crash on them the way bsdtar does.
$archive = Join-Path ([IO.Path]::GetTempPath()) ("push-media-{0}.tar" -f [guid]::NewGuid())
try {
    $stream = [IO.File]::Create($archive)
    try {
        $writer = [System.Formats.Tar.TarWriter]::new($stream, $false)
        try {
            foreach ($e in $entries) {
                foreach ($file in $e.Items) {
                    $rel = [IO.Path]::GetRelativePath($e.Parent, $file.FullName)
                    $writer.WriteEntry($file.FullName, ($rel -replace '\\', '/'))
                }
            }
        }
        finally { $writer.Dispose() }
    }
    finally { $stream.Dispose() }

    $quoted = ($entries | ForEach-Object { "'" + ($_.Name -replace "'", "'\''") + "'" }) -join ' '
    $remote = "set -e; mkdir -p '$Dest'; tar -xf - -C '$Dest'; cd '$Dest'; chown -R 1000:1000 $quoted; echo PUSH_OK"

    $stdout = Join-Path ([IO.Path]::GetTempPath()) ("push-media-{0}.out" -f [guid]::NewGuid())
    $stderr = Join-Path ([IO.Path]::GetTempPath()) ("push-media-{0}.err" -f [guid]::NewGuid())
    try {
        $proc = Start-Process -FilePath 'ssh' -NoNewWindow -Wait -PassThru `
            -ArgumentList @('-i', $Key, $SshHost, $remote) `
            -RedirectStandardInput $archive `
            -RedirectStandardOutput $stdout `
            -RedirectStandardError $stderr

        $err = (Get-Content $stderr -Raw -ErrorAction SilentlyContinue)
        if ($proc.ExitCode -ne 0) {
            if ($err) { Write-Host $err.TrimEnd() }
            throw "transfer failed (ssh exit $($proc.ExitCode))"
        }
    }
    finally {
        Remove-Item $stdout, $stderr -ErrorAction SilentlyContinue
    }
}
finally {
    Remove-Item $archive -ErrorAction SilentlyContinue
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
