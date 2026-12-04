[CmdletBinding()]
param(
    [string]$PythonExe,
    [string]$Wheelhouse,
    [string]$SigningThumbprint,
    [string]$SignTool,
    [string]$TimestampUrl,
    [switch]$RequireSignature,
    [switch]$SkipSelfTest,
    [string]$DependencySources
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

if ([System.Environment]::OSVersion.Platform -ne [System.PlatformID]::Win32NT) {
    throw "Questa build PyInstaller deve essere eseguita su Windows."
}

if ($RequireSignature -and -not $SigningThumbprint) {
    throw "La build con firma obbligatoria richiede -SigningThumbprint."
}
if ($SigningThumbprint) {
    if ($SigningThumbprint -notmatch '^[a-fA-F0-9]{40}$' -or $TimestampUrl -notmatch '^https?://') {
        throw "Per firmare servono un thumbprint Authenticode e -TimestampUrl RFC 3161."
    }
    if (-not $SignTool) {
        $sdkRoot = Join-Path ${env:ProgramFiles(x86)} 'Windows Kits\10\bin'
        $sdkTool = Get-ChildItem -LiteralPath $sdkRoot -Directory -ErrorAction SilentlyContinue |
            Sort-Object Name -Descending | ForEach-Object { Join-Path $_.FullName 'x64\signtool.exe' } |
            Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
        if (-not $sdkTool) { throw "SignTool non trovato. Indicarlo con -SignTool." }
        $SignTool = $sdkTool
    }
    $SignTool = (Resolve-Path -LiteralPath $SignTool).Path
}

function Invoke-Checked {
    param([string]$Command, [string[]]$Arguments)

    & $Command @Arguments
    if ($LASTEXITCODE -ne 0) {
        throw "Comando fallito con exit code $LASTEXITCODE`: $Command $($Arguments -join ' ')"
    }
}

function Publish-File {
    param([string]$Source, [string]$Destination, [string]$Backup)

    if ([System.IO.File]::Exists($Destination)) {
        [System.IO.File]::Replace($Source, $Destination, $Backup)
    } else {
        [System.IO.File]::Move($Source, $Destination)
    }
}

function Publish-BuildOutputs {
    param([hashtable[]]$Files, [string]$Workspace, [ref]$KeepWorkspace)

    $published = [System.Collections.Generic.List[hashtable]]::new()
    try {
        foreach ($file in $Files) {
            Publish-File $file.Source $file.Destination $file.Backup
            $published.Add($file)
        }
    }
    catch {
        $publishError = $_
        $rollbackErrors = [System.Collections.Generic.List[string]]::new()
        for ($index = $published.Count - 1; $index -ge 0; $index--) {
            $item = $published[$index]
            try {
                if ([System.IO.File]::Exists($item.Backup)) {
                    $discard = Join-Path $Workspace ("rollback-" + [System.IO.Path]::GetFileName($item.Destination))
                    Publish-File $item.Backup $item.Destination $discard
                } else {
                    [System.IO.File]::Delete($item.Destination)
                }
            }
            catch {
                $rollbackErrors.Add("$($item.Destination) ($($_.Exception.Message))")
            }
        }

        $message = "Pubblicazione fallita per '$($file.Destination)': $($publishError.Exception.Message)"
        if ($rollbackErrors.Count -gt 0) {
            $KeepWorkspace.Value = $true
            $message += " Ripristino incompleto per $($rollbackErrors -join ', '). Backup in '$Workspace'."
        }
        throw [System.IO.IOException]::new($message, $publishError.Exception)
    }
}

function Remove-BuildWorkspace {
    param([string]$Directory, [string]$Parent)

    $item = Get-Item -LiteralPath $Directory -ErrorAction SilentlyContinue
    if ($null -eq $item) {
        return
    }
    if (-not $item.PSIsContainer -or $item.Parent.FullName -ne $Parent -or
        $item.Name -notlike 'windows-*' -or
        ($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint)) {
        throw "Percorso temporaneo inatteso: $Directory"
    }
    for ($attempt = 0; $attempt -lt 12; $attempt++) {
        try {
            Remove-Item -LiteralPath $item.FullName -Recurse -Force -ErrorAction Stop
            return
        }
        catch {
            if ($attempt -eq 11) {
                Write-Warning "Impossibile rimuovere l'ambiente di build: $Directory. $($_.Exception.Message)"
            } else {
                Start-Sleep -Milliseconds ([Math]::Min(2000, (250 * ($attempt + 1))))
            }
        }
    }
}

$projectRoot = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot "..")).Path
$buildRoot = Join-Path $projectRoot "build"
$distPath = Join-Path $projectRoot "dist"
$exeName = "PDFSecureRedactor.exe"
$outputExe = Join-Path $distPath $exeName
$hashPath = "$outputExe.sha256.txt"
$defaultWheelhouse = Join-Path $buildRoot "wheelhouse"
if (-not $Wheelhouse -and (Test-Path -LiteralPath $defaultWheelhouse -PathType Container)) {
    $Wheelhouse = $defaultWheelhouse
}
$wheelhouseUri = $null
if ($Wheelhouse) {
    $wheelDirectory = Get-Item -LiteralPath $Wheelhouse
    if (-not $wheelDirectory.PSIsContainer -or
        -not (Get-ChildItem -LiteralPath $wheelDirectory.FullName -Filter '*.whl' -File | Select-Object -First 1)) {
        throw "La cartella delle wheel deve contenere i pacchetti .whl: $Wheelhouse"
    }
    $wheelhouseUri = ([Uri]$wheelDirectory.FullName).AbsoluteUri
}
$defaultDependencySources = Join-Path $buildRoot 'release-sources'
if (-not $DependencySources -and (Test-Path -LiteralPath $defaultDependencySources -PathType Container)) {
    $DependencySources = $defaultDependencySources
}
if ($DependencySources) {
    $DependencySources = (Resolve-Path -LiteralPath $DependencySources).Path
}

$launcherArgs = @()
if ($PythonExe) {
    $launcher = (Resolve-Path -LiteralPath $PythonExe).Path
} else {
    $pyLauncher = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue |
        Select-Object -First 1
    if ($pyLauncher) {
        $launcher = $pyLauncher.Source
        $launcherArgs = @("-3.12")
    } else {
        $localVenv = Join-Path $projectRoot ".venv"
        $pythonCommand = Get-Command python.exe -CommandType Application -All -ErrorAction SilentlyContinue |
            Where-Object { -not $_.Source.StartsWith("$localVenv\", [StringComparison]::OrdinalIgnoreCase) } |
            Select-Object -First 1
        if (-not $pythonCommand) {
            throw "Installa Python 3.12 x64 oppure indica l'interprete con -PythonExe."
        }
        $launcher = $pythonCommand.Source
    }
}

$checkPython = "import sys, sysconfig; sys.exit(0 if sys.version_info[:3] == (3, 12, 10) and sysconfig.get_platform() == 'win-amd64' else 1)"
& $launcher @launcherArgs -I -c $checkPython
if ($LASTEXITCODE -ne 0) {
    throw "La build richiede Python 3.12.10 x64. Usa -PythonExe per indicarlo."
}

$buildDirectory = [System.IO.Directory]::CreateDirectory($buildRoot)
if ($buildDirectory.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
    throw "La cartella di build deve essere una directory locale: $buildRoot"
}

$workspace = $null
$keepWorkspace = $false
$oldConfig = $env:PYINSTALLER_CONFIG_DIR
$oldBytecodeSetting = $env:PYTHONDONTWRITEBYTECODE
try {
    $makeWorkspace = "import sys, tempfile; print(tempfile.mkdtemp(prefix='windows-', dir=sys.argv[1]))"
    $workspace = Invoke-Checked $launcher ($launcherArgs + @("-I", "-c", $makeWorkspace, $buildRoot))
    $venv = Join-Path $workspace "venv"
    $sourceStage = Join-Path $workspace "src"
    $stagedDist = Join-Path $workspace "dist"
    $stagedExe = Join-Path $stagedDist $exeName
    $stagedHash = "$stagedExe.sha256.txt"
    $stagedInventory = "$stagedExe.inventory.json"
    $workPath = Join-Path $workspace "pyinstaller"
    $env:PYINSTALLER_CONFIG_DIR = Join-Path $workspace "cache"
    $env:PYTHONDONTWRITEBYTECODE = "1"
    $python = Join-Path $venv "Scripts\python.exe"

    Write-Host "Creazione dell'ambiente temporaneo Python 3.12..."
    Invoke-Checked $launcher ($launcherArgs + @("-I", "-m", "venv", $venv))

    # Keep package build metadata out of the working copy as well.
    [System.IO.Directory]::CreateDirectory($sourceStage) | Out-Null
    $sourceEntries = @(
        "pyproject.toml", "README.md", "LICENSE", "THIRD_PARTY_NOTICES.txt",
        "requirements.txt", ".gitignore", "pdf_secure_redactor", "packaging"
    )
    foreach ($entry in $sourceEntries) {
        Copy-Item -LiteralPath (Join-Path $projectRoot $entry) -Destination $sourceStage -Recurse
    }
    $stagedScripts = Join-Path $sourceStage 'scripts'
    [void][System.IO.Directory]::CreateDirectory($stagedScripts)
    foreach ($entry in @('build_windows.ps1', 'windows_inventory.py', 'windows_notices.py',
        'test_windows_release.ps1')) {
        Copy-Item -LiteralPath (Join-Path $PSScriptRoot $entry) -Destination $stagedScripts
    }
    $spec = Join-Path $sourceStage "packaging\PDFSecureRedactor.spec"
    $lock = Join-Path $sourceStage "packaging\requirements-windows.lock"
    Push-Location -LiteralPath $sourceStage
    try {
        Write-Host "Installazione delle dipendenze di build..."
        $previousNoIndex = $env:PIP_NO_INDEX
        $previousFindLinks = $env:PIP_FIND_LINKS
        $previousPipConfig = $env:PIP_CONFIG_FILE
        try {
            if ($wheelhouseUri) {
                Write-Host "Installazione offline da $($wheelDirectory.FullName)"
                $env:PIP_NO_INDEX = "1"
                $env:PIP_FIND_LINKS = $wheelhouseUri
                $env:PIP_CONFIG_FILE = "nul"
            }
            Invoke-Checked $python @(
                "-I", "-B", "-m", "pip", "install", "--disable-pip-version-check",
                "--no-compile", "--require-hashes", "--only-binary=:all:", "-r", $lock
            )
            Invoke-Checked $python @("-I", "-m", "pip", "check")
        }
        catch {
            if (-not $wheelhouseUri) {
                Write-Warning "Se l'indice pip e inaccessibile, usa -Wheelhouse con una raccolta locale di file .whl."
            }
            throw
        }
        finally {
            $env:PIP_NO_INDEX = $previousNoIndex
            $env:PIP_FIND_LINKS = $previousFindLinks
            $env:PIP_CONFIG_FILE = $previousPipConfig
        }

        Write-Host "Build one-file windowed..."
        Invoke-Checked $python @(
            "-I", "-m", "PyInstaller", "--noconfirm", "--clean",
            "--distpath", $stagedDist, "--workpath", $workPath, $spec
        )
    }
    finally {
        Pop-Location
    }

    if (-not (Test-Path -LiteralPath $stagedExe -PathType Leaf)) {
        throw "PyInstaller non ha prodotto l'eseguibile atteso: $stagedExe"
    }

    $appVersion = Invoke-Checked $python @(
        "-I", "-c", "import runpy, sys; print(runpy.run_path(sys.argv[1])['__version__'])",
        (Join-Path $sourceStage "pdf_secure_redactor\__init__.py")
    )
    $exeVersion = (Get-Item -LiteralPath $stagedExe).VersionInfo
    if ($exeVersion.FileVersion -ne "$appVersion.0" -or $exeVersion.ProductVersion -ne $appVersion) {
        throw "Versione EXE inattesa. Attesa $appVersion.0, trovata $($exeVersion.FileVersion)."
    }

    $archiveListing = (Invoke-Checked $python @(
        "-I", "-m", "PyInstaller.utils.cliutils.archive_viewer", "-l", "-b", $stagedExe
    )) -join "`n"
    $requiredEntries = [ordered]@{
        "QtCore" = "PySide6[\\/].*QtCore.*\.pyd"
        "QtGui" = "PySide6[\\/].*QtGui.*\.pyd"
        "QtWidgets" = "PySide6[\\/].*QtWidgets.*\.pyd"
        "Qt Windows platform plugin" = "qwindows\.dll"
        "Qt offscreen platform plugin" = "qoffscreen\.dll"
        "PyMuPDF extension" = "pymupdf[\\/].*_mupdf.*\.pyd"
        "MuPDF runtime" = "mupdfcpp64\.dll"
        "pikepdf extension" = "pikepdf[\\/].*_core.*\.pyd"
        "qpdf runtime" = "qpdf.*\.dll"
        "lxml etree extension" = "lxml[\\/]etree[^\r\n]*\.pyd"
        "Pillow ImageCms extension" = "PIL[\\/].*_imagingcms.*\.pyd"
    }
    foreach ($entry in $requiredEntries.GetEnumerator()) {
        if ($archiveListing -notmatch $entry.Value) {
            throw "Componente assente dall'archivio ($($entry.Key)): $($entry.Value)"
        }
    }
    if ($archiveListing -match 'lxml[\\/]objectify[^\r\n]*\.pyd') {
        throw "lxml.objectify e ancora presente nell'archivio."
    }

    if ($SigningThumbprint) {
        Invoke-Checked $SignTool @('sign', '/sha1', $SigningThumbprint, '/fd', 'SHA256',
            '/tr', $TimestampUrl, '/td', 'SHA256', $stagedExe)
        Invoke-Checked $SignTool @('verify', '/pa', '/all', $stagedExe)
        if ((Get-AuthenticodeSignature -LiteralPath $stagedExe).Status -ne 'Valid') {
            throw 'La firma Authenticode non risulta valida.'
        }
    }

    if (-not $SkipSelfTest) {
        Write-Host "Self-test dell'eseguibile..."
        $selfTest = Start-Process -FilePath $stagedExe -ArgumentList "--self-test" `
            -WorkingDirectory $workspace -WindowStyle Hidden -Wait -PassThru
        if ($selfTest.ExitCode -ne 0) {
            throw "Self-test fallito con exit code $($selfTest.ExitCode)."
        }
    }

    $hash = (Get-FileHash -LiteralPath $stagedExe -Algorithm SHA256).Hash.ToLowerInvariant()
    [System.IO.File]::WriteAllText(
        $stagedHash, "$hash  $exeName$([System.Environment]::NewLine)",
        [System.Text.UTF8Encoding]::new($false)
    )
    $signature = [string](Get-AuthenticodeSignature -LiteralPath $stagedExe).Status
    $inventoryArguments = @('-I', (Join-Path $stagedScripts 'windows_inventory.py'),
        $stagedExe, $sourceStage, $signature)
    if ($DependencySources) {
        $inventoryArguments += @('--dependency-sources', $DependencySources)
    }
    Invoke-Checked $python $inventoryArguments

    # Publish the executable last and roll back all earlier replacements if it fails.
    $distDirectory = [System.IO.Directory]::CreateDirectory($distPath)
    if ($distDirectory.Attributes -band [System.IO.FileAttributes]::ReparsePoint) {
        throw "La cartella di destinazione deve essere una directory locale: $distPath"
    }
    $previousHash = Join-Path $workspace "previous.sha256.txt"
    $inventoryPath = "$outputExe.inventory.json"
    $previousInventory = Join-Path $workspace 'previous.inventory.json'
    $sourceName = 'PDFSecureRedactor-source.zip'
    $dependencySourceName = 'PDFSecureRedactor-dependency-sources.zip'
    $outputs = @(
        @{
            Source = Join-Path $stagedDist $sourceName
            Destination = Join-Path $distPath $sourceName
            Backup = Join-Path $workspace $sourceName
        }
    )
    if ($DependencySources) {
        $outputs += @{
            Source = Join-Path $stagedDist $dependencySourceName
            Destination = Join-Path $distPath $dependencySourceName
            Backup = Join-Path $workspace $dependencySourceName
        }
    }
    $outputs += @(
        @{ Source = $stagedHash; Destination = $hashPath; Backup = $previousHash },
        @{ Source = $stagedInventory; Destination = $inventoryPath; Backup = $previousInventory },
        @{ Source = $stagedExe; Destination = $outputExe; Backup = (Join-Path $workspace 'previous.exe') }
    )
    $publishLock = [System.IO.File]::Open(
        (Join-Path $buildRoot 'windows-publish.lock'),
        [System.IO.FileMode]::OpenOrCreate,
        [System.IO.FileAccess]::Write,
        [System.IO.FileShare]::None
    )
    try {
        Publish-BuildOutputs $outputs $workspace ([ref]$keepWorkspace)
    }
    finally {
        $publishLock.Dispose()
    }

    Write-Host "Build completata."
    Write-Host "EXE:    $outputExe"
    Write-Host "SHA256: $hashPath"
    Write-Host "Inventario: $inventoryPath"
    Write-Host "Sorgente: $(Join-Path $distPath $sourceName)"
    if ($DependencySources) {
        Write-Host "Sorgenti dipendenze: $(Join-Path $distPath $dependencySourceName)"
    }
}
finally {
    $env:PYINSTALLER_CONFIG_DIR = $oldConfig
    $env:PYTHONDONTWRITEBYTECODE = $oldBytecodeSetting
    if ($workspace -and -not $keepWorkspace) {
        Remove-BuildWorkspace $workspace $buildRoot
    }
}
