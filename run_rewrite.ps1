[CmdletBinding()]
param(
    [Parameter(Mandatory = $true, Position = 0)]
    [ValidateNotNullOrEmpty()]
    [string]$Rewrite,

    [ValidateRange(1, 1024)]
    [int]$MaxWorkers = 4,

    [ValidateNotNullOrEmpty()]
    [string]$Image = "phyloflow-runtime:1.0",

    [switch]$DryRun
)

$ErrorActionPreference = "Stop"

$repositoryRoot = [System.IO.Path]::GetFullPath($PSScriptRoot)
$projectsRoot = Join-Path $repositoryRoot "phyloflow_workspace\projects"

if ([System.IO.Path]::IsPathRooted($Rewrite)) {
    $rewriteRoot = [System.IO.Path]::GetFullPath($Rewrite)
}
else {
    if ($Rewrite -match '[\\/]') {
        throw "Informe apenas o nome do rewrite ou um caminho absoluto."
    }
    $rewriteRoot = [System.IO.Path]::GetFullPath((Join-Path $projectsRoot $Rewrite))
}

$projectRoot = Join-Path $rewriteRoot "project"
$requiredFiles = @(
    (Join-Path $projectRoot "parsl_workflow.py"),
    (Join-Path $projectRoot "config\default.ini"),
    (Join-Path $projectRoot "config\work.config"),
    (Join-Path $projectRoot "config\parsl.env")
)

if (-not (Test-Path -LiteralPath $projectRoot -PathType Container)) {
    throw "Projeto do rewrite nao encontrado: $projectRoot"
}

foreach ($requiredFile in $requiredFiles) {
    if (-not (Test-Path -LiteralPath $requiredFile -PathType Leaf)) {
        throw "Arquivo obrigatorio nao encontrado: $requiredFile"
    }
}

$fullProjectRoot = [System.IO.Path]::GetFullPath($projectRoot)
$repositoryPrefix = $repositoryRoot.TrimEnd('\') + '\'
if (-not $fullProjectRoot.StartsWith(
    $repositoryPrefix,
    [System.StringComparison]::OrdinalIgnoreCase
)) {
    throw "O rewrite precisa estar dentro de $repositoryRoot para ser montado no container."
}
$relativeProject = $fullProjectRoot.Substring($repositoryPrefix.Length)

$containerProject = "/workspace/" + ($relativeProject -replace '\\', '/')
$containerCommand = (
    "source /opt/conda/etc/profile.d/conda.sh && " +
    "conda activate phyloflow-runtime && " +
    "source config/parsl.env && " +
    "python parsl_workflow.py -s default.ini -w work.config " +
    "-r runinfo -m $MaxWorkers"
)

$dockerArguments = @(
    "run",
    "--rm",
    "--network", "none",
    "-v", "${repositoryRoot}:/workspace",
    "-w", $containerProject,
    $Image,
    "bash", "-lc", $containerCommand
)

if ($DryRun) {
    $displayArguments = $dockerArguments | ForEach-Object {
        if ($_ -match '[\s;&|]') { '"' + ($_ -replace '"', '\"') + '"' } else { $_ }
    }
    Write-Host ("docker " + ($displayArguments -join " "))
    return
}

if (-not (Get-Command docker -ErrorAction SilentlyContinue)) {
    throw "Docker nao foi encontrado no PATH."
}

Write-Host "Executando rewrite: $([System.IO.Path]::GetFileName($rewriteRoot))"
Write-Host "Max workers: $MaxWorkers"
Write-Host "Imagem: $Image"

& docker @dockerArguments
$dockerExitCode = $LASTEXITCODE
if ($dockerExitCode -ne 0) {
    Write-Error "A execucao Docker terminou com codigo $dockerExitCode."
}
exit $dockerExitCode
