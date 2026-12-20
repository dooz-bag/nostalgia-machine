<#
.SYNOPSIS
    Prepare the Cartoon Network channel's media: bumps, commercials and logo.

.DESCRIPTION
    Thin wrapper around `prepare-channel.ps1`, kept so existing notes and habits
    keep working. The channel's collections live in
    `scripts/channels/cartoon-network.json`; edit that to add or remove an item.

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

& (Join-Path $PSScriptRoot 'prepare-channel.ps1') -Channel cartoon-network @PSBoundParameters
