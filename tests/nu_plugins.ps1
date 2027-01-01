$ErrorActionPreference = 'Stop'
$repository = Split-Path $PSScriptRoot
$script = Join-Path $repository 'ansible/roles/windows/files/nu-plugins.ps1'
$nuShim = (Get-Command nu.exe -CommandType Application).Source
$nu = ((& $nuShim --no-config-file -c '$nu.current-exe | path expand') | Out-String).Trim()
$work = Join-Path $env:TEMP ('shell-nu-plugin-test-' + [Guid]::NewGuid().ToString('N'))
$null = New-Item -ItemType Directory -Path $work
$registry = Join-Path $work 'new-home\.config\nushell\plugin.msgpackz'
$config = Join-Path $work 'config.nu'
[IO.File]::WriteAllText($config, '')
$core = @('formats', 'gstat', 'inc', 'polars', 'query')

try {
    $first = & $script -NuPath $nu -PluginConfig $registry
    if (-not $first.changed -or @($first.added).Count -ne 5) {
        throw "First registration was not reported as changed: $($first | ConvertTo-Json -Compress)"
    }
    $second = & $script -NuPath $nu -PluginConfig $registry
    if ($second.changed -or @($second.added).Count) {
        throw "Second registration was not idempotent: $($second | ConvertTo-Json -Compress)"
    }
    $null = & $script -NuPath $nu -PluginConfig $registry -Verify $true

    $raw = & $nu --config $config --env-config $config --plugin-config $registry `
        -c 'plugin list | select name version filename | to json'
    if ($LASTEXITCODE -ne 0) { throw "Could not inspect test plugin registry ($LASTEXITCODE)." }
    $json = (($raw | ForEach-Object { [string]$_ }) -join "`n")
    $entries = ConvertFrom-Json -InputObject $json
    if ($entries.Count -ne 5) {
        throw "Unexpected plugin registry contents: $raw"
    }
    $names = @($entries.name | Sort-Object)
    $expectedNames = @($core | Sort-Object)
    if (($names -join ',') -ne ($expectedNames -join ',')) {
        throw "Unexpected registered plugin names: $($names -join ',')"
    }
    'Nushell Scoop plugin registration, idempotence and verify passed.'
}
finally {
    if ([IO.Directory]::Exists($work)) { [IO.Directory]::Delete($work, $true) }
}
