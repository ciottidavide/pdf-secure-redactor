[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Exe,
    [Parameter(Mandatory)][string]$EvidenceDirectory,
    [string]$VeraPdf,
    [switch]$RequireSignature
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$artifact = (Get-Item -LiteralPath $Exe).FullName
$expected = ((Get-Content -LiteralPath "$artifact.sha256.txt" -Raw).Trim() -split '\s+')[0]
$actual = (Get-FileHash -LiteralPath $artifact -Algorithm SHA256).Hash
$inventory = Get-Content -LiteralPath "$artifact.inventory.json" -Raw | ConvertFrom-Json
if ($actual -ne $expected -or $actual -ne $inventory.artifact.sha256) {
    throw 'EXE, checksum e inventario non corrispondono.'
}
$signature = [string](Get-AuthenticodeSignature -LiteralPath $artifact).Status
if ($signature -ne $inventory.artifact.authenticode -or ($RequireSignature -and $signature -ne 'Valid')) {
    throw "Stato Authenticode inatteso: $signature"
}

$evidence = [System.IO.Directory]::CreateDirectory($EvidenceDirectory).FullName
$pdf = Join-Path $evidence 'export-prova.pdf'
$proof = Join-Path $evidence 'verifica.json'
if ((Test-Path -LiteralPath $pdf) -or (Test-Path -LiteralPath $proof)) {
    throw 'Usare una directory di evidenza senza risultati di prove precedenti.'
}
$argumentList = @('--self-test', '--self-test-native', '--self-test-export', ('"{0}"' -f $pdf))
$process = Start-Process -FilePath $artifact -ArgumentList $argumentList `
    -WorkingDirectory $evidence -WindowStyle Hidden -Wait -PassThru
if ($process.ExitCode -ne 0 -or -not (Test-Path -LiteralPath $pdf -PathType Leaf)) {
    throw "Self-test nativo o export fallito: $($process.ExitCode)"
}

$pdfHash = (Get-FileHash -LiteralPath $pdf -Algorithm SHA256).Hash
$validation = @{ state = 'not_run' }
if ($VeraPdf) {
    $validator = (Resolve-Path -LiteralPath $VeraPdf).Path
    $version = (& $validator --version) -join "`n"
    if ($LASTEXITCODE -ne 0) { throw 'Lettura della versione veraPDF fallita.' }
    $raw = (& $validator -f 2b --format xml $pdf) -join "`n"
    if ($LASTEXITCODE -ne 0) { throw "veraPDF ha restituito $LASTEXITCODE." }
    [xml]$xml = $raw
    $report = $xml.SelectSingleNode('//*[local-name()="validationReport"]')
    if ($null -eq $report -or $report.GetAttribute('isCompliant') -ne 'true') {
        throw 'veraPDF non ha confermato la conformità PDF/A-2b.'
    }
    if ($pdfHash -ne (Get-FileHash -LiteralPath $pdf -Algorithm SHA256).Hash) {
        throw 'Il PDF è cambiato durante la prova.'
    }
    $validation = @{ state = 'compliant'; profile = '2b'; version = $version }
}

[ordered]@{
    exe_sha256 = $actual
    authenticode = $signature
    os = [Environment]::OSVersion.VersionString
    qt_platform = 'windows'
    self_test = 'passed'
    exported_pdf_sha256 = $pdfHash
    verapdf = $validation
} | ConvertTo-Json -Depth 4 | Set-Content -LiteralPath $proof -Encoding UTF8
Get-Content -LiteralPath $proof
