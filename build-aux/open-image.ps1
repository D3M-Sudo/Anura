# Open a saved Windows screenshot in the Anura source build under WSLg.
# With no ImagePath, show a native Windows file picker.
[CmdletBinding()]
param(
    [Parameter(Position = 0)]
    [string]$ImagePath,
    [string]$Distribution = 'kali-linux',
    [string]$LinuxUser = 'madmax10',
    [string]$SourceDirectory = '/home/madmax10/Anura'
)

$ErrorActionPreference = 'Stop'

if (-not $ImagePath) {
    Add-Type -AssemblyName System.Windows.Forms
    $dialog = [System.Windows.Forms.OpenFileDialog]::new()
    try {
        $dialog.Title = 'Open a saved screenshot in Anura'
        $dialog.Filter = 'Images|*.png;*.jpg;*.jpeg;*.webp;*.avif;*.tif;*.tiff;*.bmp;*.gif|All files|*.*'
        $dialog.Multiselect = $false
        if ($dialog.ShowDialog() -ne [System.Windows.Forms.DialogResult]::OK) {
            return
        }
        $ImagePath = $dialog.FileName
    }
    finally {
        $dialog.Dispose()
    }
}

$image = Get-Item -LiteralPath $ImagePath
if ($image.PSIsContainer -or $image.PSProvider.Name -ne 'FileSystem') {
    throw 'ImagePath must point to a local image file.'
}

# Pass paths as separate native arguments, never interpolate them into shell code.
$linuxPath = & wsl.exe -d $Distribution -u $LinuxUser -- wslpath -a -u $image.FullName
if ($LASTEXITCODE -ne 0 -or -not $linuxPath) {
    throw 'Could not convert the selected image path for WSL.'
}

$entryPoint = 'import sys, tomllib; from pathlib import Path; from anura.main import main; sys.exit(main(tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]))'
& wsl.exe -d $Distribution -u $LinuxUser --cd $SourceDirectory -- env `
    "GSETTINGS_SCHEMA_DIR=$SourceDirectory/builddir" `
    .venv/bin/python -c $entryPoint --file $linuxPath.Trim()
if ($LASTEXITCODE -ne 0) {
    throw "Anura exited with code $LASTEXITCODE."
}
