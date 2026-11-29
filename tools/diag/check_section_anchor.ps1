# Read-only diagnostic for the "section image anchor" failure.
# ASCII only: safe for Windows PowerShell 5.1 without BOM issues.
# It never writes to the workbook. It only reads shapes and cell values.
#
# Usage:
#   powershell -NoProfile -ExecutionPolicy Bypass -File check_section_anchor.ps1 -LedgerFile "D:\path\ledger.xls"
#
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$LedgerFile,
    [string]$OutFile = "$env:TEMP\gdl_anchor_report.txt",
    [string]$SheetName = ""
)

$ErrorActionPreference = "Stop"
$ProgressPreference = "SilentlyContinue"
$lines = New-Object System.Collections.Generic.List[string]

function Add-Line([string]$text = "") { $lines.Add($text) }

Add-Line "=== GDL section-image anchor diagnostic ==="
Add-Line ("time     : " + (Get-Date -Format "yyyy-MM-dd HH:mm:ss"))
Add-Line ("ledger   : " + $LedgerFile)
Add-Line ("exists   : " + (Test-Path -LiteralPath $LedgerFile))
if (-not (Test-Path -LiteralPath $LedgerFile)) {
    Add-Line "RESULT   : FILE NOT FOUND"
    $lines | Set-Content -LiteralPath $OutFile -Encoding UTF8
    Get-Content -LiteralPath $OutFile
    exit 2
}
$fi = Get-Item -LiteralPath $LedgerFile
Add-Line ("size     : " + $fi.Length + " bytes")
Add-Line ("modified : " + $fi.LastWriteTime.ToString("yyyy-MM-dd HH:mm:ss"))

$xl = $null
$wb = $null
try {
    $xl = New-Object -ComObject Excel.Application
    $xl.Visible = $false
    $xl.DisplayAlerts = $false
    $xl.AskToUpdateLinks = $false
    # UpdateLinks=0, ReadOnly=$true, AddToMru=$false -> never touch the file
    $wb = $xl.Workbooks.Open($LedgerFile, 0, $true, [Type]::Missing, [Type]::Missing,
        [Type]::Missing, $true)
    $sheets = @()
    for ($i = 1; $i -le $wb.Worksheets.Count; $i++) { $sheets += $wb.Worksheets.Item($i) }
    Add-Line ("sheets   : " + $sheets.Count)
    Add-Line ""

    foreach ($sheet in $sheets) {
        if ($SheetName -ne "" -and $sheet.Name -ne $SheetName) { continue }
        $used = $sheet.UsedRange
        $firstRow = $used.Row
        $lastRow = $used.Row + $used.Rows.Count - 1
        Add-Line ("--- SHEET [" + $sheet.Name + "] ---")
        Add-Line ("usedRange: " + $used.Address() + "  lastRow=" + $lastRow)

        # One COM round trip for the whole block instead of per-cell reads.
        $lastDataRow = 0
        if ($lastRow -ge 1) {
            $block = $sheet.Range("A1:O" + $lastRow).Value2
            for ($r = 1; $r -le $lastRow; $r++) {
                for ($c = 1; $c -le 15; $c++) {
                    $v = $block[$r, $c]
                    if ($null -ne $v -and "$v" -ne "") {
                        if ($r -gt $lastDataRow) { $lastDataRow = $r }
                        break
                    }
                }
            }
        }
        $nextRow = $lastDataRow + 2
        Add-Line ("headerRow : " + $firstRow + "   lastDataRow=" + $lastDataRow + "   nextRow(append)=" + $nextRow)

        $shapeCount = $sheet.Shapes.Count
        Add-Line ("shapes    : " + $shapeCount)

        $gxNames = @{}
        $mismatch = @()
        $gxCount = 0
        for ($s = 1; $s -le $shapeCount; $s++) {
            $sh = $sheet.Shapes.Item($s)
            $nm = [string]$sh.Name
            if ($nm -match '^(GX_SECTION|DWG_SECTION)_(\d+)$') {
                $gxCount++
                $wantRow = [int]$Matches[2]
                $actRow = [int]$sh.TopLeftCell.Row
                $actCol = [int]$sh.TopLeftCell.Column
                if (-not $gxNames.ContainsKey($nm)) { $gxNames[$nm] = @() }
                $gxNames[$nm] += ("R" + $actRow + "C" + $actCol)
                if ($actRow -ne $wantRow -or $actCol -ne 5) {
                    $mismatch += ("name=" + $nm + " expect=R" + $wantRow + "C5 actual=R" + $actRow + "C" + $actCol)
                }
            }
        }
        Add-Line ("sectionImages: " + $gxCount)

        $dups = @()
        foreach ($k in $gxNames.Keys) {
            if ($gxNames[$k].Count -gt 1) { $dups += ("name=" + $k + " -> " + ($gxNames[$k] -join ", ")) }
        }
        Add-Line ("DUPLICATE NAMES: " + $dups.Count)
        foreach ($d in $dups) { Add-Line ("  " + $d) }

        Add-Line ("NAME/ANCHOR MISMATCH: " + $mismatch.Count)
        foreach ($m in $mismatch) { Add-Line ("  " + $m) }

        $target = "GX_SECTION_" + $nextRow
        $targetInfo = "not found"
        for ($s = 1; $s -le $shapeCount; $s++) {
            $sh = $sheet.Shapes.Item($s)
            if ([string]$sh.Name -eq $target) {
                $targetInfo = ("EXISTS at R" + $sh.TopLeftCell.Row + "C" + $sh.TopLeftCell.Column)
                break
            }
        }
        Add-Line ("target name : " + $target + "  -> " + $targetInfo)

        if ($targetInfo -ne "not found") {
            Add-Line "VERDICT : COLLISION - a shape already uses the next append row name."
            Add-Line "          Next admission of a row " + $nextRow + " drawing will fail with 'anchor verification'."
        }
        elseif ($dups.Count -gt 0) {
            Add-Line "VERDICT : duplicate section-image names exist (may collide on later appends)."
        }
        elseif ($mismatch.Count -gt 0) {
            Add-Line "VERDICT : some section images are anchored off their name row (leftovers)."
        }
        else {
            Add-Line "VERDICT : clean - no name collision detected on this sheet."
        }
        Add-Line ""
    }
}
catch {
    Add-Line ("ERROR    : " + $_.Exception.Message)
}
finally {
    if ($wb -ne $null) { try { $wb.Close($false) } catch {} }
    if ($xl -ne $null) { try { $xl.Quit() } catch {} }
    if ($xl -ne $null) { try { [void][Runtime.InteropServices.Marshal]::ReleaseComObject($xl) } catch {} }
    [GC]::Collect()
}

$lines | Set-Content -LiteralPath $OutFile -Encoding UTF8
Add-Line ""
Write-Output ("report saved to: " + $OutFile)
Get-Content -LiteralPath $OutFile
