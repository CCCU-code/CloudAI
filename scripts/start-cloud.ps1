$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $projectRoot '.venv\Scripts\python.exe'
$hostName = if ($env:HOST) { $env:HOST } else { '127.0.0.1' }
$port = if ($env:PORT) { $env:PORT } else { '8008' }

if (-not (Test-Path -LiteralPath $pythonExe)) {
    throw 'Missing project virtual environment; run scripts\setup.ps1 first.'
}

if (-not $env:CAMPUS_ALLOWED_ORIGINS) {
    $env:CAMPUS_ALLOWED_ORIGINS = 'http://127.0.0.1:8008,http://localhost:8008'
}
if (-not $env:CAMPUS_ALLOWED_HOSTS) {
    $env:CAMPUS_ALLOWED_HOSTS = '127.0.0.1,localhost'
}
$env:CAMPUS_BM25_SEARCH = if ($env:CAMPUS_BM25_SEARCH) { $env:CAMPUS_BM25_SEARCH } else { '1' }
$env:CAMPUS_SEMANTIC_SEARCH = if ($env:CAMPUS_SEMANTIC_SEARCH) { $env:CAMPUS_SEMANTIC_SEARCH } else { '1' }
$env:CAMPUS_RERANK_ENABLED = if ($env:CAMPUS_RERANK_ENABLED) { $env:CAMPUS_RERANK_ENABLED } else { '1' }
$env:LLM_MODEL = if ($env:LLM_MODEL) { $env:LLM_MODEL } else { 'deepseek-chat' }
$env:PYTHONIOENCODING = 'utf-8'

& $pythonExe -c "from app.config import LLM_API_KEY; raise SystemExit(0 if LLM_API_KEY else 1)"
if ($LASTEXITCODE -ne 0) {
    throw 'DeepSeek API key is not configured; run scripts\configure-cloud-model.ps1 first.'
}

if ($env:CAMPUS_SEMANTIC_SEARCH -eq '1') {
    $ollamaUrl = if ($env:OLLAMA_URL) { $env:OLLAMA_URL } else { 'http://127.0.0.1:11434' }
    $embedModel = if ($env:EMBED_MODEL) { $env:EMBED_MODEL } else { 'qwen3-embedding:0.6b' }
    try {
        $tags = Invoke-RestMethod -Uri ($ollamaUrl.TrimEnd('/') + '/api/tags') -TimeoutSec 5
        if (-not @($tags.models | Where-Object { $_.name -eq $embedModel })) {
            throw "Ollama embedding model $embedModel is missing; run ollama pull qwen3-embedding:0.6b first."
        }
    } catch {
        throw $_
    }
}

Write-Output "Starting DeepSeek cloud mode at http://${hostName}:${port}"
Write-Output 'The local process runs PDF processing, database, BM25 and Ollama vector retrieval; DeepSeek generates answers in the cloud.'
& $pythonExe -m uvicorn app.main:app --host $hostName --port $port
if ($LASTEXITCODE -ne 0) {
    throw 'Cloud mode failed to start.'
}
