param(
    [int]$Port = 8787,
    [switch]$NoBrowser
)

$ErrorActionPreference = "Stop"
$ServerScript = Join-Path $PSScriptRoot "server.py"
$ExtraArgs = @("--port", "$Port")
if ($NoBrowser) {
    $ExtraArgs += "--no-browser"
}

if (Get-Command python -ErrorAction SilentlyContinue) {
    python $ServerScript @ExtraArgs
} elseif (Get-Command uv -ErrorAction SilentlyContinue) {
    uv run python $ServerScript @ExtraArgs
} else {
    throw "python または uv が見つかりません。"
}
