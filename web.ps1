$interpreter = $env:PYTHON
if (-not $interpreter) {
    $interpreter = if (Get-Command python -ErrorAction SilentlyContinue) { "python" } else { "py" }
}
& $interpreter -u (Join-Path $PSScriptRoot "server.py") @args
exit $LASTEXITCODE
