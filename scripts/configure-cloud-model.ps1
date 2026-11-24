param(
    [string]$ApiBase = 'https://api.deepseek.com',
    [string]$Model = 'deepseek-chat'
)
$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$runtimeFile = Join-Path $projectRoot '.secrets\runtime.json'
New-Item -ItemType Directory -Force -Path (Split-Path -Parent $runtimeFile) | Out-Null

$secure = Read-Host 'DeepSeek API Key (input hidden)' -AsSecureString
$pointer = [Runtime.InteropServices.Marshal]::SecureStringToBSTR($secure)
try {
    $apiKey = [Runtime.InteropServices.Marshal]::PtrToStringBSTR($pointer)
}
finally {
    [Runtime.InteropServices.Marshal]::ZeroFreeBSTR($pointer)
}
if ([string]::IsNullOrWhiteSpace($apiKey)) {
    throw 'API Key cannot be empty.'
}

$runtime = @{}
if (Test-Path -LiteralPath $runtimeFile) {
    $existing = Get-Content -Raw -LiteralPath $runtimeFile -Encoding UTF8 | ConvertFrom-Json
    foreach ($property in $existing.PSObject.Properties) {
        $runtime[$property.Name] = $property.Value
    }
}
$runtime['LLM_API_BASE'] = $ApiBase.TrimEnd('/')
$runtime['LLM_API_KEY'] = $apiKey.Trim()
$runtime['LLM_MODEL'] = $Model

$json = $runtime | ConvertTo-Json -Depth 5
[IO.File]::WriteAllText($runtimeFile, $json + "`n", (New-Object System.Text.UTF8Encoding($false)))
Write-Output 'Cloud model configuration saved to .secrets\runtime.json.'
Write-Output 'Restart the local service for the setting to take effect.'
