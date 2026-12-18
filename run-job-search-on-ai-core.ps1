param([switch]$Latest)

$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.UTF8Encoding]::new($false)
$report = Join-Path (Split-Path $PSScriptRoot) 'AIHawk U.S. job search.md'
$openssh = Join-Path $env:SystemRoot 'System32\OpenSSH\ssh.exe'
$operation = if ($Latest) { '--latest' } else { '--export' }
$target = $env:AIHAWK_SSH_TARGET
if (-not $target) { throw 'Set AIHAWK_SSH_TARGET to your SSH hostname or user@host.' }
if ($target -notmatch '^([a-zA-Z0-9_.-]+@)?[a-zA-Z0-9][a-zA-Z0-9_.-]*$') { throw 'Invalid AIHAWK_SSH_TARGET.' }
Write-Host 'Sign in to the AIHawk host.'
$wroteReport = $false
& $openssh -o StrictHostKeyChecking=yes -o ConnectTimeout=8 -o ServerAliveInterval=25 $target "cd ~/aihawk-micro && sh run-job-search.sh $operation" | ForEach-Object {
    if ($_.StartsWith('REPORT_B64 ')) {
        [IO.File]::WriteAllBytes($report, [Convert]::FromBase64String($_.Substring(11)))
        $wroteReport = $true
        Write-Host "Report saved to $report"
    } else {
        Write-Host $_
    }
}
$code = $LASTEXITCODE
if ($wroteReport) { Start-Process -FilePath $report }
exit $code
