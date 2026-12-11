<#
.SYNOPSIS
  Provisions everything the Claims Triage Assistant needs on Azure and writes .env.

  Creates (idempotent: safe to re-run):
    - Resource group
    - Azure AI Foundry resource (kind AIServices, project management enabled) + Foundry project
    - Model deployments: chat model (default gpt-4.1-mini), small model (gpt-4.1-nano), text-embedding-3-small
    - Azure AI Search service (system-assigned identity, Entra ID + key auth)
    - Log Analytics workspace + Application Insights
    - Project connections: Azure AI Search (for the Agent Service search tool) and Application Insights (tracing)
    - Role assignments for you and for the search service's managed identity

.EXAMPLE
  .\infra\provision.ps1 -Location eastus2
  .\infra\provision.ps1 -Location swedencentral -SearchSku free
  .\infra\provision.ps1 -ChatModel gpt-5.1 -ChatModelVersion 2025-11-13     # if gpt-4.1-mini cannot be deployed
#>
param(
    [string]$Prefix = "claimstriage",
    [string]$Location = "eastus2",
    [string]$ResourceGroup = "rg-claims-triage",
    [ValidateSet("free", "basic")] [string]$SearchSku = "basic",
    # Azure AI Search may be in another region than Foundry (regional capacity varies). Tried in order.
    [string[]]$SearchLocations = @(),
    [string]$ChatModel = "gpt-4.1-mini",
    [string]$ChatModelVersion = "2025-04-14",
    [string]$SmallModel = "gpt-4.1-nano",
    [string]$SmallModelVersion = "2025-04-14",
    [switch]$SkipSmallModel,
    [string]$EmbeddingModel = "text-embedding-3-small",
    [string]$EmbeddingModelVersion = "1",
    [string]$EmbeddingSku = "Standard",
    [int]$ChatCapacity = 150,
    [int]$EmbeddingCapacity = 50
)

$ErrorActionPreference = "Stop"
$RepoRoot = Split-Path -Parent $PSScriptRoot

function Write-Step([string]$Text) { Write-Host "`n==> $Text" -ForegroundColor Cyan }

function Invoke-Az {
    # Runs az with the given arguments; throws on failure; returns trimmed stdout.
    # 'Continue' locally: in Windows PowerShell 5.1 az's stderr warnings would otherwise abort the script.
    $ErrorActionPreference = "Continue"
    $out = & az @args 2>&1
    if ($LASTEXITCODE -ne 0) { throw "az $($args -join ' ') failed:`n$($out | Out-String)" }
    return (($out | Where-Object { $_ -isnot [System.Management.Automation.ErrorRecord] }) -join "`n").Trim()
}

function Test-Az {
    # Returns $true if the az command succeeds (used for "does it exist?" checks).
    $ErrorActionPreference = "Continue"
    & az @args 1>$null 2>$null
    return ($LASTEXITCODE -eq 0)
}

function Write-JsonFile([string]$Path, [string]$Json) {
    [System.IO.File]::WriteAllText($Path, $Json, (New-Object System.Text.UTF8Encoding $false))
}

# Built-in role definition IDs (stable even when Microsoft renames a role, e.g. 'Azure AI User' -> 'Foundry User').
$RoleIds = @{
    "Foundry User"                   = "53ca6127-db72-4b80-b1b0-d745d6d5456d"   # formerly "Azure AI User"
    "Cognitive Services OpenAI User" = "5e0bd9bd-7b93-4f28-af87-19fc36ad61bd"
    "Search Index Data Contributor"  = "8ebe5a00-799e-43f5-93ac-243d3dce84a7"
    "Search Service Contributor"     = "7ca78c08-252a-4471-8644-bb5ff32d4ba0"
}

function Grant-Role([string]$PrincipalId, [string]$PrincipalType, [string]$RoleName, [string]$Scope) {
    $Role = $RoleIds[$RoleName]
    # (no JMESPath functions here: az.cmd mangles parentheses such as length(@) on Windows)
    try {
        $existing = Invoke-Az role assignment list --assignee $PrincipalId --role $Role --scope $Scope --query "[].id" -o tsv
        if ($existing) { Write-Host "    role '$RoleName' already assigned"; return }
        Invoke-Az role assignment create --assignee-object-id $PrincipalId --assignee-principal-type $PrincipalType --role $Role --scope $Scope -o none | Out-Null
        Write-Host "    granted '$RoleName'"
    } catch {
        Write-Warning "Could not grant '$RoleName' on $Scope. Ask a subscription Owner/User Access Administrator to grant it. $_"
    }
}

function New-Deployment([string]$Name, [string]$Model, [string]$Version, [string]$Sku, [int]$Capacity) {
    if (Test-Az cognitiveservices account deployment show -g $ResourceGroup -n $FoundryName --deployment-name $Name) {
        Write-Host "    deployment '$Name' exists"; return $true
    }
    try {
        Invoke-Az cognitiveservices account deployment create -g $ResourceGroup -n $FoundryName --deployment-name $Name `
            --model-format OpenAI --model-name $Model --model-version $Version --sku-name $Sku --sku-capacity $Capacity -o none | Out-Null
        Write-Host "    deployed '$Name' ($Model $Version, $Sku, capacity $Capacity)"
        return $true
    } catch {
        Write-Warning "Deployment of $Model $Version failed (quota, region or the model is deprecated for new deployments). $_"
        return $false
    }
}

# ------------------------------------------------------------------------------------------------
Write-Step "Checking Azure CLI sign-in"
$account = Invoke-Az account show -o json | ConvertFrom-Json
$SubscriptionId = $account.id
Write-Host "    subscription: $($account.name) ($SubscriptionId)"
Invoke-Az config set extension.use_dynamic_install=yes_without_prompt -o none | Out-Null

# Deterministic suffix so re-runs reuse the same globally-unique names.
$sha = [System.Security.Cryptography.SHA256]::Create()
$hash = ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes("$SubscriptionId/$ResourceGroup")))).Replace("-", "").Substring(0, 6).ToLower()
$FoundryName = "$Prefix-ai-$hash"
$ProjectName = "$Prefix-project"
$SearchName = "$Prefix-srch-$hash"
$LogName = "$Prefix-log-$hash"
$AppInsightsName = "$Prefix-appi-$hash"
$SearchConnection = "claims-search"
$AppInsightsConnection = "claims-appinsights"

Write-Step "Resource group $ResourceGroup ($Location)"
Invoke-Az group create -n $ResourceGroup -l $Location -o none | Out-Null

Write-Step "Azure AI Foundry resource $FoundryName"
if (-not (Test-Az cognitiveservices account show -g $ResourceGroup -n $FoundryName)) {
    Invoke-Az cognitiveservices account create -g $ResourceGroup -n $FoundryName -l $Location --kind AIServices --sku S0 `
        --custom-domain $FoundryName --allow-project-management --yes -o none | Out-Null
}
$FoundryId = Invoke-Az cognitiveservices account show -g $ResourceGroup -n $FoundryName --query id -o tsv

Write-Step "Foundry project $ProjectName"
if (-not (Test-Az cognitiveservices account project show -g $ResourceGroup -n $FoundryName --project-name $ProjectName)) {
    Invoke-Az cognitiveservices account project create -g $ResourceGroup -n $FoundryName --project-name $ProjectName -l $Location `
        --display-name "Claims Triage" --description "Multi-agent insurance claims triage assistant" --assign-identity -o none | Out-Null
}
$ProjectId = "$FoundryId/projects/$ProjectName"
$ProjectEndpoint = "https://$FoundryName.services.ai.azure.com/api/projects/$ProjectName"
$OpenAIEndpoint = "https://$FoundryName.openai.azure.com/"

Write-Step "Model deployments"
$chatOk = New-Deployment $ChatModel $ChatModel $ChatModelVersion "GlobalStandard" $ChatCapacity
if (-not $chatOk) {
    throw "The chat model could not be deployed. Re-run with e.g. -ChatModel gpt-5.1 -ChatModelVersion 2025-11-13 (it must support function tools in the Agent Service)."
}
$smallOk = $false
if (-not $SkipSmallModel) { $smallOk = New-Deployment $SmallModel $SmallModel $SmallModelVersion "GlobalStandard" $ChatCapacity }
$embOk = New-Deployment $EmbeddingModel $EmbeddingModel $EmbeddingModelVersion $EmbeddingSku $EmbeddingCapacity
if (-not $embOk) { throw "The embedding model could not be deployed; try -EmbeddingSku GlobalStandard or another region." }

Write-Step "Azure AI Search $SearchName ($SearchSku)"
if (-not (Test-Az search service show -g $ResourceGroup -n $SearchName)) {
    $candidates = @($SearchLocations) + @($Location, "eastus", "centralus", "westus3", "westus2", "southcentralus") | Where-Object { $_ } | Select-Object -Unique
    $created = $false
    foreach ($loc in $candidates) {
        $searchArgs = @("search", "service", "create", "-g", $ResourceGroup, "-n", $SearchName, "-l", $loc, "--sku", $SearchSku,
            "--identity-type", "SystemAssigned", "--auth-options", "aadOrApiKey", "--aad-auth-failure-mode", "http401WithBearerChallenge", "-o", "none")
        if ($SearchSku -ne "free") { $searchArgs += @("--semantic-search", "free") }
        try {
            Invoke-Az @searchArgs | Out-Null
            Write-Host "    created in $loc"
            $created = $true
            break
        } catch {
            if ("$_" -match "InsufficientResourcesAvailable|SkuNotAvailable|not available") {
                Write-Warning "No Azure AI Search capacity in $loc; trying the next region."
                continue
            }
            throw
        }
    }
    if (-not $created) { throw "Could not create Azure AI Search in any of: $($candidates -join ', '). Re-run with -SearchLocations <region>." }
}
$SearchId = Invoke-Az search service show -g $ResourceGroup -n $SearchName --query id -o tsv
$SearchPrincipal = Invoke-Az search service show -g $ResourceGroup -n $SearchName --query identity.principalId -o tsv
$SearchLocation = Invoke-Az search service show -g $ResourceGroup -n $SearchName --query location -o tsv
$SearchEndpoint = "https://$SearchName.search.windows.net"
Write-Host "    search service in $SearchLocation"

Write-Step "Log Analytics + Application Insights"
if (-not (Test-Az monitor log-analytics workspace show -g $ResourceGroup -n $LogName)) {
    Invoke-Az monitor log-analytics workspace create -g $ResourceGroup -n $LogName -l $Location -o none | Out-Null
}
$LogId = Invoke-Az monitor log-analytics workspace show -g $ResourceGroup -n $LogName --query id -o tsv
if (-not (Test-Az monitor app-insights component show -g $ResourceGroup --app $AppInsightsName)) {
    Invoke-Az monitor app-insights component create -g $ResourceGroup --app $AppInsightsName -l $Location --workspace $LogId --application-type web -o none | Out-Null
}
$AppInsightsId = Invoke-Az monitor app-insights component show -g $ResourceGroup --app $AppInsightsName --query id -o tsv
$AppInsightsConn = Invoke-Az monitor app-insights component show -g $ResourceGroup --app $AppInsightsName --query connectionString -o tsv

Write-Step "Role assignments"
$UserId = $null
try { $UserId = Invoke-Az ad signed-in-user show --query id -o tsv } catch { Write-Warning "Could not read your user object id; skipping your role assignments." }
if ($UserId) {
    Write-Host "  you ($UserId):"
    Grant-Role $UserId "User" "Foundry User" $FoundryId                        # agents, threads, runs, deployments
    Grant-Role $UserId "User" "Cognitive Services OpenAI User" $FoundryId              # embeddings with Entra ID
    Grant-Role $UserId "User" "Search Index Data Contributor" $SearchId                # read/write index documents
    Grant-Role $UserId "User" "Search Service Contributor" $SearchId                   # create/update indexes
}
Write-Host "  search service managed identity ($SearchPrincipal):"
Grant-Role $SearchPrincipal "ServicePrincipal" "Cognitive Services OpenAI User" $FoundryId   # index vectorizer -> embeddings

Write-Step "Project connections"
$tmp = Join-Path $env:TEMP "claims-conn-$([guid]::NewGuid()).json"
try {
    $searchKey = Invoke-Az search admin-key show -g $ResourceGroup --service-name $SearchName --query primaryKey -o tsv
    $searchBody = @{ properties = @{
            category = "CognitiveSearch"; target = $SearchEndpoint; authType = "ApiKey"; isSharedToAll = $true
            credentials = @{ key = $searchKey }
            metadata = @{ ApiType = "Azure"; ResourceId = $SearchId; location = $SearchLocation } } } | ConvertTo-Json -Depth 5
    Write-JsonFile $tmp $searchBody
    Invoke-Az rest --method put --url "https://management.azure.com$ProjectId/connections/$($SearchConnection)?api-version=2025-06-01" --body "@$tmp" -o none | Out-Null
    Write-Host "    connection '$SearchConnection' -> $SearchEndpoint"

    $appiBody = @{ properties = @{
            category = "AppInsights"; target = $AppInsightsId; authType = "ApiKey"; isSharedToAll = $true
            credentials = @{ key = $AppInsightsConn }
            metadata = @{ ApiType = "Azure"; ResourceId = $AppInsightsId } } } | ConvertTo-Json -Depth 5
    Write-JsonFile $tmp $appiBody
    try {
        Invoke-Az rest --method put --url "https://management.azure.com$ProjectId/connections/$($AppInsightsConnection)?api-version=2025-06-01" --body "@$tmp" -o none | Out-Null
        Write-Host "    connection '$AppInsightsConnection' -> $AppInsightsName (Foundry portal > Tracing)"
    } catch {
        Write-Warning "Could not connect Application Insights to the project automatically; connect it in the portal (Observability > Tracing). APPLICATIONINSIGHTS_CONNECTION_STRING in .env still sends traces. $_"
    }
} finally {
    Remove-Item $tmp -ErrorAction SilentlyContinue
}

Write-Step "Writing .env"
$envPath = Join-Path $RepoRoot ".env"
if (Test-Path $envPath) {
    $backup = "$envPath.bak-$(Get-Date -Format yyyyMMdd-HHmmss)"
    Copy-Item $envPath $backup
    Write-Host "    existing .env backed up to $backup"
}
$smallLine = if ($smallOk) { $SmallModel } else { "" }
$envText = @"
# Generated by infra/provision.ps1 on $(Get-Date -Format s)
PROJECT_ENDPOINT=$ProjectEndpoint
USE_MOCK_LLM=false
MODEL_DEPLOYMENT_NAME=$ChatModel
MODEL_SUPERVISOR=$smallLine
MODEL_INTAKE=$smallLine
MODEL_ANOMALY=
MODEL_BRIEFING=
AGENT_RUN_TIMEOUT_S=120
AGENT_MAX_RETRIES=2
CLEANUP_AGENTS=true

KNOWLEDGE_BACKEND=azure_ai_search
MEMORY_BACKEND=azure_ai_search
AZURE_SEARCH_ENDPOINT=$SearchEndpoint
AZURE_SEARCH_KNOWLEDGE_INDEX=claims-knowledge
AZURE_SEARCH_MEMORY_INDEX=claims-memory
AZURE_SEARCH_CONNECTION_NAME=$SearchConnection
AZURE_SEARCH_QUERY_TYPE=vector_simple_hybrid

AZURE_OPENAI_ENDPOINT=$OpenAIEndpoint
EMBEDDING_DEPLOYMENT_NAME=$EmbeddingModel
EMBEDDING_MODEL=$EmbeddingModel
EMBEDDING_DIMENSIONS=1536

FOUNDRY_TRACING=true
APPLICATIONINSIGHTS_CONNECTION_STRING=$AppInsightsConn
AZURE_TRACING_GEN_AI_CONTENT_RECORDING_ENABLED=true
OTEL_CONSOLE=false
"@
Write-JsonFile $envPath $envText

Write-Step "Done"
Write-Host @"
  Foundry resource : $FoundryName
  Project endpoint : $ProjectEndpoint
  Search service   : $SearchEndpoint
  App Insights     : $AppInsightsName
  Models           : $ChatModel$(if ($smallOk) { ", $SmallModel" }), $EmbeddingModel

Next (role assignments can take 5-10 minutes to apply):
  python -m claims_triage.setup_azure all
  python -m claims_triage.setup_azure check
  python -m claims_triage.main --foundry --reset-memory
"@
