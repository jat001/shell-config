[CmdletBinding()]
param(
    [Parameter(Mandatory)]
    [string]$NuPath,
    [string]$PluginConfig,
    [bool]$Verify = $false
)

$ErrorActionPreference = 'Stop'
$corePlugins = @('formats', 'gstat', 'inc', 'polars', 'query')
$work = Join-Path $env:TEMP ('shell-nu-plugins-' + [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $work
$emptyConfig = Join-Path $work 'config.nu'
[IO.File]::WriteAllText($emptyConfig, '')

function Invoke-Nu {
    param(
        [string[]]$NuArguments,
        [hashtable]$ExtraEnvironment = @{}
    )

    $savedEnvironment = @{}
    foreach ($key in $ExtraEnvironment.Keys) {
        $savedEnvironment[$key] = [Environment]::GetEnvironmentVariable($key, 'Process')
        [Environment]::SetEnvironmentVariable($key, [string]$ExtraEnvironment[$key], 'Process')
    }
    $savedPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = 'Continue'
        $global:LASTEXITCODE = 0
        $output = & $NuPath @NuArguments 2>&1
        $code = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $savedPreference
        foreach ($key in $savedEnvironment.Keys) {
            [Environment]::SetEnvironmentVariable($key, $savedEnvironment[$key], 'Process')
        }
    }

    $text = (($output | ForEach-Object { [string]$_ }) -join "`n").Trim()
    $ansi = [string][char]27
    $plain = $text -replace ($ansi + '\][^\x07]*(?:\x07|\x1b\\)'), ''
    $plain = $plain -replace ($ansi + '\[[0-?]*[ -/]*[@-~]'), ''
    if ($code -ne 0 -or $plain -match '(?m)^\s*(?:Error|error):') {
        throw "Nushell command failed ($code): $($NuArguments -join ' ')`n$plain"
    }
    return $text
}

function Read-NuPluginRegistry {
    param([string]$RegistryPath)

    if (-not [IO.Directory]::Exists((Split-Path -Parent $RegistryPath))) { return }
    $raw = Invoke-Nu @(
        '--config', $emptyConfig,
        '--env-config', $emptyConfig,
        '--plugin-config', $RegistryPath,
        '-c', 'plugin list | select name version filename | to json'
    )
    $entries = @($raw | ConvertFrom-Json)
    return $entries
}

function Test-NuPluginRegistered {
    param(
        [object[]]$Entries,
        [string]$Name,
        [string]$Version,
        [string]$Path
    )

    foreach ($entry in $Entries) {
        if ($entry.name -ne $Name -or $entry.version -ne $Version) { continue }
        $registered = [IO.Path]::GetFullPath([string]$entry.filename)
        if ([string]::Equals($registered, $Path, [StringComparison]::OrdinalIgnoreCase)) { return $true }
    }
    return $false
}

try {
    $runnerArguments = @('--config', $emptyConfig, '--env-config', $emptyConfig)
    $version = (Invoke-Nu @('--config', $emptyConfig, '--env-config', $emptyConfig, '-c', '(version).version')).Trim()
    $currentNu = (Invoke-Nu @('--config', $emptyConfig, '--env-config', $emptyConfig, '-c', '$nu.current-exe | path expand')).Trim()
    $nuDirectory = Split-Path -Parent $currentNu
    if (-not $PluginConfig) {
        $PluginConfig = (Invoke-Nu @($runnerArguments + @('-c', '$nu.plugin-path'))).Trim()
    }
    if (-not $PluginConfig) { throw 'Nushell returned an empty plugin registry path.' }

    $paths = @{}
    foreach ($name in $corePlugins) {
        $candidate = Join-Path $nuDirectory ("nu_plugin_{0}.exe" -f $name)
        if (-not [IO.File]::Exists($candidate)) { throw "Missing Nushell plugin: $candidate" }
        $paths[$name] = [IO.Path]::GetFullPath($candidate)
    }

    $entries = Read-NuPluginRegistry $PluginConfig
    $pending = @($corePlugins | Where-Object {
            -not (Test-NuPluginRegistered $entries $_ $version $paths[$_])
        })
    if ($Verify -and $pending.Count) {
        throw "Core Nushell plugins are not registered correctly: $($pending -join ', ')"
    }

    $added = [Collections.Generic.List[string]]::new()
    foreach ($name in $pending) {
        if ($Verify) { continue }
        $null = [IO.Directory]::CreateDirectory((Split-Path -Parent $PluginConfig))
        $null = Invoke-Nu -NuArguments @(
            '--config', $emptyConfig, '--env-config', $emptyConfig, '-c',
            'plugin add --plugin-config $env.SHELL_NU_PLUGIN_CONFIG $env.SHELL_NU_PLUGIN_PATH'
        ) -ExtraEnvironment @{
            SHELL_NU_PLUGIN_CONFIG = $PluginConfig
            SHELL_NU_PLUGIN_PATH   = $paths[$name]
        }
        $entries = Read-NuPluginRegistry $PluginConfig
        if (-not (Test-NuPluginRegistered $entries $name $version $paths[$name])) {
            throw "Nushell did not register plugin correctly: $name"
        }
        $added.Add($name)
    }

    $smoke = @(
        @{ name = 'inc'; code = '41 | inc | to json'; expected = @('42'); environment = @{} },
        @{
            name        = 'formats'
            code        = '$env.SHELL_NU_SMOKE_INPUT | from ini | get section.key | to json'
            expected    = @('"value"')
            environment = @{ SHELL_NU_SMOKE_INPUT = "[section]`nkey = value`n" }
        },
        @{ name = 'gstat'; code = 'gstat | get repo_name | to json'; expected = @('"no_repository"'); environment = @{} },
        @{
            name        = 'query'
            code        = '$env.SHELL_NU_SMOKE_INPUT | query json answer | to json'
            expected    = @('42')
            environment = @{ SHELL_NU_SMOKE_INPUT = '{"answer": 42}' }
        },
        @{
            name        = 'polars'
            code        = '[{a: 1}] | polars into-df | describe | to json'
            expected    = @('"NuDataFrame"', '"polars_dataframe"')
            environment = @{}
        }
    )
    foreach ($check in $smoke) {
        $pluginList = ConvertTo-Json -InputObject @($paths[$check.name]) -Compress
        Push-Location $work
        try {
            $output = Invoke-Nu -NuArguments @(
                '--no-config-file', '--plugins', $pluginList, '-c', $check.code
            ) -ExtraEnvironment $check.environment
        }
        finally {
            Pop-Location
        }
        if ($check.expected -notcontains $output) {
            throw "Unexpected $($check.name) plugin output: $output"
        }
    }

    $result = [pscustomobject]@{
        changed       = ($added.Count -gt 0)
        added         = @($added)
        plugin_config = $PluginConfig
    }
    if (Test-Path variable:Ansible) {
        $Ansible.Changed = [bool]$result.changed
        $Ansible.Result = $result
    }
    else {
        $result
    }
}
finally {
    if ([IO.Directory]::Exists($work)) { [IO.Directory]::Delete($work, $true) }
}
