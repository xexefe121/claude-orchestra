$ErrorActionPreference = 'Stop'
$failed = 0
foreach ($suite in @('codex-run-tests.ps1', 'agy-run-tests.ps1')) {
    try {
        # Continue, so stderr lines from a failing suite are captured instead of stopping this script.
        $ErrorActionPreference = 'Continue'
        $output = @(& powershell.exe -NoProfile -ExecutionPolicy Bypass -File (Join-Path $PSScriptRoot $suite) 2>&1)
        $code = $LASTEXITCODE
        $ErrorActionPreference = 'Stop'
        if ($code -eq 0) {
            Write-Output "PASS $suite"
            continue
        }
        # A failed assertion throws "FAIL: ..."; show that line, else the last non-empty line.
        $lines = @($output | ForEach-Object { "$_" } | Where-Object { $_.Trim() })
        $detail = @($lines | Where-Object { $_ -match 'FAIL:' } | Select-Object -First 1)
        if (-not $detail) { $detail = @($lines | Select-Object -Last 1) }
        $detail = $detail -join ' '
        Write-Output "FAIL ${suite}: exit=$code $detail"
    } catch {
        $ErrorActionPreference = 'Stop'
        Write-Output "FAIL ${suite}: $($_.Exception.Message)"
    }
    $failed++
}
if ($failed -gt 0) { exit 1 }
exit 0
