if (-not $env:GK_LLM_MODEL) {
    $env:GK_LLM_MODEL = 'phi3:latest'
}
if (-not $env:GK_LLM_TIMEOUT) {
    $env:GK_LLM_TIMEOUT = '180'
}

& (Join-Path $PSScriptRoot '.venv\Scripts\python.exe') -m uvicorn gatekeeper.app:app --host 127.0.0.1 --port 8000
exit $LASTEXITCODE
