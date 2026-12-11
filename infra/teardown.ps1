<#
.SYNOPSIS
  Deletes the resource group created by provision.ps1 (all Foundry, Search and monitoring resources).
  The Foundry (AIServices) resource is soft-deleted; it is purged too so the name can be reused.
#>
param(
    [string]$ResourceGroup = "rg-claims-triage",
    [switch]$Yes
)
$ErrorActionPreference = "Stop"

$accounts = az cognitiveservices account list -g $ResourceGroup --query "[].{name:name, location:location}" -o json | ConvertFrom-Json
if (-not $Yes) {
    $answer = Read-Host "Delete resource group '$ResourceGroup' and everything in it? Type the group name to confirm"
    if ($answer -ne $ResourceGroup) { Write-Host "Cancelled."; exit 1 }
}
az group delete -n $ResourceGroup --yes
foreach ($a in $accounts) {
    Write-Host "Purging soft-deleted Foundry resource $($a.name)"
    az cognitiveservices account purge -g $ResourceGroup -n $a.name -l $a.location
}
Write-Host "Done."
