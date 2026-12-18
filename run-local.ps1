param(
    [string]$Resume,
    [string]$Workspace
)

$ErrorActionPreference = 'Stop'
$python = Join-Path $PSScriptRoot '.venv\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw 'Install AIHawk in the project .venv first. See docs/local-inference.md.'
}

$server = $null
$previousLocalKey = $env:AIHAWK_LOCAL_API_KEY
try {
    if (-not $Workspace) {
        $Workspace = Join-Path $PSScriptRoot '.aihawk\municipal-jobs'
        $settings = Join-Path $Workspace 'aihawk.yaml'
        if (-not (Test-Path -LiteralPath $settings -PathType Leaf)) {
            New-Item -ItemType Directory -Path $Workspace -Force | Out-Null
            Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'examples\municipal-jobs.yaml') -Destination $settings
        }

        $runtime = Join-Path $PSScriptRoot '.aihawk\smoke-runtime'
        $exe = Join-Path $runtime 'llama\llama-server.exe'
        $model = Join-Path $runtime 'qwen2.5-1.5b-instruct-q4_k_m.gguf'
        if (-not (Test-Path -LiteralPath $exe -PathType Leaf) -or -not (Test-Path -LiteralPath $model -PathType Leaf)) {
            throw 'The portable llama.cpp runtime and Qwen model are missing. See docs/local-inference.md.'
        }

        if (Get-NetTCPConnection -State Listen -LocalPort 18080 -ErrorAction SilentlyContinue) {
            throw 'Port 18080 is already in use. For a separate model server, use -Workspace with its settings.'
        }
        $env:AIHAWK_LOCAL_API_KEY = [Guid]::NewGuid().ToString('N')
        $previousLlamaKey = $env:LLAMA_API_KEY
        try {
            $env:LLAMA_API_KEY = $env:AIHAWK_LOCAL_API_KEY
            $server = Start-Process -FilePath $exe -WorkingDirectory (Split-Path $exe) -WindowStyle Hidden -PassThru `
                -ArgumentList @('--model', ('"' + $model + '"'), '--alias', 'qwen2.5-1.5b-local', '--host', '127.0.0.1', '--port', '18080',
                    '--ctx-size', '8192', '--parallel', '1', '--threads', '6', '--n-gpu-layers', '0') `
                -RedirectStandardOutput (Join-Path $runtime 'server.out.log') -RedirectStandardError (Join-Path $runtime 'server.err.log')
        } finally {
            $env:LLAMA_API_KEY = $previousLlamaKey
        }
        $ready = $false
        $headers = @{ Authorization = "Bearer $env:AIHAWK_LOCAL_API_KEY" }
        for ($attempt = 0; $attempt -lt 30 -and -not $ready -and -not $server.HasExited; $attempt++) {
            try {
                $models = Invoke-RestMethod 'http://127.0.0.1:18080/v1/models' -Headers $headers -MaximumRedirection 0 -TimeoutSec 2
                $ready = $models.data.id -contains 'qwen2.5-1.5b-local'
            } catch {
                Start-Sleep -Seconds 1
            }
        }
        if (-not $ready) { throw "The local model did not start. See $runtime\server.err.log." }
    }

    $arguments = @('-m', 'aihawk', '--local', '--workspace', $Workspace)
    if ($Resume) { $arguments += (Resolve-Path -LiteralPath $Resume).Path }
    & $python @arguments
    $code = $LASTEXITCODE
} finally {
    $env:AIHAWK_LOCAL_API_KEY = $previousLocalKey
    if ($server -and -not $server.HasExited) { Stop-Process -InputObject $server }
}
exit $code
