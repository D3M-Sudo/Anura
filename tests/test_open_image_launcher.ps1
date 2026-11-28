# Run with pwsh -File tests/test_open_image_launcher.ps1 (no Pester required).
$ErrorActionPreference = 'Stop'
$launcher = Join-Path $PSScriptRoot '../build-aux/open-image.ps1'
$testDirectory = Join-Path ([System.IO.Path]::GetTempPath()) ([guid]::NewGuid().ToString())
$null = New-Item -ItemType Directory -Path $testDirectory
$image = Join-Path $testDirectory "screenshot's [test]; image.png"
[System.IO.File]::Create($image).Dispose()
$calls = [System.Collections.Generic.List[object]]::new()

# Shadow only the external executable within this test's scope.
Set-Item Function:wsl.exe -Value ({
    $calls.Add(@($args))
    $global:LASTEXITCODE = 0
    if ($args -contains 'wslpath') {
        return "/mnt/c/screenshot's [test]; image.png"
    }
}.GetNewClosure())

try {
    & $launcher -ImagePath $image
    if ($calls.Count -ne 2) {
        throw 'Expected path conversion and one launch.'
    }
    $conversion = $calls[0]
    if ($conversion[-1] -ne (Get-Item -LiteralPath $image).FullName) {
        throw 'The Windows image path was not preserved.'
    }
    $launch = $calls[1]
    if ($launch[-2] -ne '--file' -or $launch[-1] -ne "/mnt/c/screenshot's [test]; image.png") {
        throw 'The Linux image path was not forwarded as one literal argument.'
    }
    if ($launch -contains 'bash' -or $launch -contains '-lc') {
        throw 'The launcher must not interpolate paths through a shell.'
    }
    $calls.Clear()
    $rejected = $false
    try {
        & $launcher -ImagePath $testDirectory
    }
    catch {
        $rejected = $true
    }
    if (-not $rejected -or $calls.Count -ne 0) {
        throw 'Directory inputs must be rejected before invoking WSL.'
    }
    Write-Output 'PASS: literal Windows paths, safe WSL forwarding, directory rejection.'
}
finally {
    Remove-Item -LiteralPath $image
    Remove-Item -LiteralPath $testDirectory
}
