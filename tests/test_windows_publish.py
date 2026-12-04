from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.skipif(
    sys.platform != "win32", reason="Uses Windows file-sharing and PowerShell 5.1"
)
def test_windows_publish_restores_outputs_when_executable_is_locked(
    tmp_path: Path,
) -> None:
    script = Path(__file__).resolve().parents[1] / "scripts" / "build_windows.ps1"
    proof = tmp_path / "test-publish.ps1"
    proof.write_text(
        r"""
$ErrorActionPreference = 'Stop'
$ast = [System.Management.Automation.Language.Parser]::ParseFile(
    $env:PDF_TEST_BUILD_SCRIPT, [ref]$null, [ref]$null
)
$functions = $ast.FindAll({
    param($node)
    $node -is [System.Management.Automation.Language.FunctionDefinitionAst] -and
        $node.Name -in @('Publish-File', 'Publish-BuildOutputs')
}, $false)
foreach ($function in $functions) {
    . ([scriptblock]::Create($function.Extent.Text))
}

$workspace = $PSScriptRoot
$files = @(
    @{ Source = "$workspace\new.hash"; Destination = "$workspace\release.hash"; Backup = "$workspace\old.hash" },
    @{ Source = "$workspace\new.zip"; Destination = "$workspace\release.zip"; Backup = "$workspace\old.zip" },
    @{ Source = "$workspace\new.exe"; Destination = "$workspace\release.exe"; Backup = "$workspace\old.exe" }
)
[IO.File]::WriteAllText($files[0].Destination, "original hash")
[IO.File]::WriteAllText($files[2].Destination, "original exe")
foreach ($file in $files) {
    [IO.File]::WriteAllText($file.Source, "new")
}

$keepWorkspace = $false
$locked = [IO.File]::Open($files[2].Destination, 'Open', 'Read', 'Read')
try {
    $hadError = $false
    try {
        Publish-BuildOutputs $files $workspace ([ref]$keepWorkspace)
    }
    catch {
        if ($_.Exception.Message -notlike '*Pubblicazione fallita*release.exe*' -or
            $_.Exception.Message -like '*Ripristino incompleto*') { throw }
        $hadError = $true
    }
    if (-not $hadError -or $keepWorkspace) { throw 'Expected a successful rollback.' }
}
finally {
    $locked.Dispose()
}
if ([IO.File]::ReadAllText($files[0].Destination) -ne 'original hash' -or
    [IO.File]::Exists($files[1].Destination) -or
    [IO.File]::ReadAllText($files[2].Destination) -ne 'original exe') {
    throw 'The failed publication changed the original outputs.'
}

foreach ($file in $files) {
    [IO.File]::WriteAllText($file.Source, "new")
}
Publish-BuildOutputs $files $workspace ([ref]$keepWorkspace)
foreach ($file in $files) {
    if ([IO.File]::ReadAllText($file.Destination) -ne 'new') {
        throw 'Retry did not publish the staged outputs.'
    }
}
""",
        encoding="ascii",
    )
    run = subprocess.run(
        [
            "powershell.exe",
            "-NoProfile",
            "-ExecutionPolicy",
            "Bypass",
            "-File",
            str(proof),
        ],
        env={**os.environ, "PDF_TEST_BUILD_SCRIPT": str(script)},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode == 0, run.stdout + run.stderr
