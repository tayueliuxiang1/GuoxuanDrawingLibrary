# collect_diag.ps1 -- READ-ONLY diagnostic collector for GuoxuanDrawingLibrary
#
# Purpose : gather evidence from a machine that has ONLY the installed program
#           (no source code, maybe no Python). Nothing is modified, deleted,
#           or installed. The database + logs are COPIED out for offline analysis.
#
# Usage   : powershell -ExecutionPolicy Bypass -File .\collect_diag.ps1
#           powershell -ExecutionPolicy Bypass -File .\collect_diag.ps1 -AppDir "D:\path\to\app"
#
# Output  : %USERPROFILE%\Desktop\gdl_diag_<timestamp>\  and a .zip beside it
#
# NOTE: keep this file pure ASCII. Windows PowerShell 5.1 reads a BOM-less .ps1
#       as ANSI and would garble any non-ASCII character.

param(
    [string]$AppDir = ""
)

$ErrorActionPreference = "Continue"
$ProgressPreference    = "SilentlyContinue"

$stamp   = Get-Date -Format "yyyyMMdd_HHmmss"
$desktop = [Environment]::GetFolderPath("Desktop")
$outRoot = Join-Path $desktop ("gdl_diag_" + $stamp)
New-Item -ItemType Directory -Path $outRoot -Force | Out-Null

$report = New-Object System.Collections.ArrayList
function Log([string]$msg) {
    Write-Host $msg
    [void]$report.Add($msg)
}

Log "=== GuoxuanDrawingLibrary diagnostic collector ==="
Log ("time      : " + (Get-Date).ToString("s"))
Log ("output dir: " + $outRoot)

# ---------------------------------------------------------------- locate app
function Find-AppDir {
    $found = @()
    $shell = New-Object -ComObject WScript.Shell
    $lnkRoots = @(
        [Environment]::GetFolderPath("Desktop"),
        [Environment]::GetFolderPath("CommonDesktopDirectory"),
        (Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs"),
        (Join-Path $env:ProgramData "Microsoft\Windows\Start Menu\Programs")
    )
    foreach ($root in $lnkRoots) {
        if (-not (Test-Path $root)) { continue }
        $links = Get-ChildItem $root -Recurse -Filter *.lnk -ErrorAction SilentlyContinue
        foreach ($lnk in $links) {
            $t = ""
            try { $t = $shell.CreateShortcut($lnk.FullName).TargetPath } catch { }
            if ($t -and ($t -like "*GuoxuanDrawingLibrary*")) { $found += (Split-Path $t) }
        }
    }
    $guess = @(
        (Join-Path $env:USERPROFILE "Documents\GuoxuanDrawingLibrary"),
        (Join-Path $env:USERPROFILE "OneDrive\Documents\GuoxuanDrawingLibrary"),
        (Join-Path $env:LOCALAPPDATA "Programs\GuoxuanDrawingLibrary"),
        (Join-Path $env:ProgramFiles "GuoxuanDrawingLibrary"),
        (Join-Path ${env:ProgramFiles(x86)} "GuoxuanDrawingLibrary"),
        "C:\GuoxuanDrawingLibrary"
    )
    foreach ($g in $guess) {
        if ($g -and (Test-Path (Join-Path $g "GuoxuanDrawingLibrary.exe"))) { $found += $g }
    }
    foreach ($d in $found) {
        if (Test-Path (Join-Path $d "GuoxuanDrawingLibrary.exe")) { return $d }
    }
    return $null
}

if (-not $AppDir -or -not (Test-Path $AppDir)) {
    $AppDir = Find-AppDir
}

if (-not $AppDir) {
    Log "RESULT: APP_DIR NOT FOUND"
    Log "Please locate GuoxuanDrawingLibrary.exe manually and re-run with -AppDir."
    $report | Set-Content (Join-Path $outRoot "00_collect_log.txt") -Encoding UTF8
    exit 1
}

$AppDir = (Resolve-Path $AppDir).Path
$exe = Join-Path $AppDir "GuoxuanDrawingLibrary.exe"
Log ("APP_DIR   : " + $AppDir)
Log ("EXE       : " + $exe)

# ------------------------------------------------------------- environment
$os = Get-CimInstance Win32_OperatingSystem
Log ("OS        : " + $os.Caption + " build " + $os.BuildNumber)
Log ("User      : " + $env:USERNAME)
Log ("PSVersion : " + $PSVersionTable.PSVersion.ToString())

$fv = ""
try {
    $vi = (Get-Item $exe).VersionInfo
    $fv = $vi.FileVersion
    if (-not $fv) { $fv = $vi.ProductVersion }
} catch { }
if (-not $fv) { $fv = "unknown" }
Log ("FileVer   : " + $fv)

# Installed version from the uninstall registry key. The display name is Chinese,
# so match on InstallLocation / DisplayIcon / UninstallString instead -- those
# always contain the ASCII folder or exe name and stay encoding-safe.
$unins = @()
foreach ($root in @("HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall",
                    "HKLM:\Software\Microsoft\Windows\CurrentVersion\Uninstall",
                    "HKLM:\Software\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall")) {
    if (-not (Test-Path $root)) { continue }
    Get-ChildItem $root -ErrorAction SilentlyContinue | ForEach-Object {
        $p = Get-ItemProperty $_.PSPath -ErrorAction SilentlyContinue
        $probe = "" + $p.InstallLocation + $p.DisplayIcon + $p.UninstallString
        if ($probe -like "*GuoxuanDrawingLibrary*") {
            $unins += ("version=" + $p.DisplayVersion + " | loc=" + $p.InstallLocation + " | key=" + $_.PSChildName)
        }
    }
}
if ($unins.Count -gt 0) { Log ("Registry  : " + ($unins -join " ;; ")) } else { Log "Registry  : no uninstall entry found" }

$proc = Get-Process -Name "GuoxuanDrawingLibrary" -ErrorAction SilentlyContinue
if ($proc) { Log "WARNING   : program is currently RUNNING; copied db may be mid-write. Close it and re-run for best results." }
else { Log "Process   : not running (good)" }

# --------------------------------------------------------------- inventory
Log ""
Log "--- directory inventory (top level) ---"
Get-ChildItem $AppDir -ErrorAction SilentlyContinue | ForEach-Object {
    Log ("  " + $_.Mode + " " + $_.Length + " " + $_.Name)
}

Log ""
Log "--- python interpreter on this machine ---"
$pyCmd = Get-Command python -ErrorAction SilentlyContinue
if (-not $pyCmd) { $pyCmd = Get-Command python3 -ErrorAction SilentlyContinue }
if ($pyCmd) {
    $pyPath = $pyCmd.Source
    $pyVer = (& $pyPath --version 2>&1)
    Log ("  found: " + $pyPath + " (" + $pyVer + ")")
} else {
    Log "  none (Python is NOT required for this collection; db is copied out instead)"
}

# --------------------------------------------------------------- copy data
$dataDir = Join-Path $outRoot "data"
New-Item -ItemType Directory -Path $dataDir -Force | Out-Null

function Copy-Found([string]$src, [string]$dstDir) {
    if (Test-Path $src) {
        New-Item -ItemType Directory -Path $dstDir -Force | Out-Null
        Copy-Item $src -Destination $dstDir -Recurse -Force
        Log ("  copied: " + $src)
        return $true
    }
    return $false
}

Log ""
Log "--- copying database (read-only copy; source untouched) ---"
$dbFiles = Get-ChildItem $AppDir -Recurse -Filter *.db -ErrorAction SilentlyContinue |
           Where-Object { $_.Length -gt 0 } | Select-Object -First 10
if ($dbFiles) {
    foreach ($f in $dbFiles) {
        Copy-Item $f.FullName -Destination $dataDir -Force
        Log ("  copied: " + $f.FullName + " (" + $f.Length + " bytes, mtime " + $f.LastWriteTime + ")")
        # SQLite WAL sidecar files, if present, are needed for a consistent read
        foreach ($ext in @("-wal", "-shm")) {
            $side = $f.FullName + $ext
            if (Test-Path $side) {
                Copy-Item $side -Destination $dataDir -Force
                Log ("    sidecar: " + (Split-Path $side -Leaf))
            }
        }
    }
} else {
    Log "  NO .db file found under APP_DIR"
}

Log ""
Log "--- copying logs ---"
foreach ($cand in @((Join-Path $AppDir "_internal\logs"), (Join-Path $AppDir "logs"))) {
    if (Copy-Found $cand (Join-Path $dataDir "logs")) { break }
}

Log ""
Log "--- copying config ---"
foreach ($cand in @((Join-Path $AppDir "_internal\config"), (Join-Path $AppDir "config"),
                    (Join-Path $env:ProgramData "GuoxuanDrawingLibrary\Config"))) {
    if (Copy-Found $cand (Join-Path $dataDir "config")) { break }
}

# ---------------------------------------- best-effort sqlite peek (optional)
$py = Get-Command python -ErrorAction SilentlyContinue
if (-not $py) { $py = Get-Command python3 -ErrorAction SilentlyContinue }
$dbMain = Get-ChildItem $dataDir -Filter *.db -ErrorAction SilentlyContinue | Select-Object -First 1
if ($py -and $dbMain) {
    Log ""
    Log "--- optional: quick sqlite peek (python available) ---"
    $pyScript = @'
import sqlite3, json, os, sys
db = sys.argv[1]
con = sqlite3.connect("file:" + db.replace("\\", "/") + "?mode=ro", uri=True)
con.row_factory = sqlite3.Row
def dump(sql, label):
    print("=== " + label + " ===")
    try:
        for r in con.execute(sql):
            print(dict(r))
    except Exception as e:
        print("  query failed:", e)
dump("SELECT name FROM sqlite_master WHERE type='table' ORDER BY name", "tables")
dump("SELECT review_status, COUNT(*) n FROM drawings GROUP BY review_status", "review_status counts")
try:
    cols = [r["name"] for r in con.execute("PRAGMA table_info(drawings)")]
    print("=== drawings columns ===")
    print(cols)
    keep = [c for c in cols if c in ("id","drawing_no","source_name","file_format","review_status","admission_status","source_file_path","metadata_json")]
    sel = ",".join(keep)
    rows = list(con.execute("SELECT " + sel + " FROM drawings WHERE review_status IN ('review_blocked','needs_reconcile') LIMIT 30"))
    print("=== blocked rows ===")
    for r in rows:
        d = dict(r)
        meta = {}
        try:
            meta = json.loads(d.get("metadata_json") or "{}")
        except Exception:
            pass
        p = d.get("source_file_path") or ""
        print("-" * 60)
        print("id=", d.get("id"), "no=", d.get("drawing_no"), "file=", d.get("source_name"))
        print("  status=", d.get("review_status"), "/", d.get("admission_status"))
        print("  path=", p, " exists=", os.path.isfile(p) if p else False)
        print("  error_message=", meta.get("error_message", ""))
        print("  s2_blocked=", meta.get("s2_blocked"), " reasons=", meta.get("s2_blocking_reasons"))
    allrows = list(con.execute("SELECT id, source_file_path FROM drawings"))
    bad = [r["id"] for r in allrows if r["source_file_path"] and not os.path.isfile(r["source_file_path"])]
    print("=== broken source paths ===")
    print("total=", len(allrows), "broken=", len(bad), "sample_ids=", bad[:30])
except Exception as e:
    print("drawings inspection failed:", e)
con.close()
'@
    $pyScriptPath = Join-Path $outRoot "peek_sqlite.py"
    $pyScript | Set-Content $pyScriptPath -Encoding UTF8
    & $py.Source $pyScriptPath $dbMain.FullName *> (Join-Path $outRoot "sqlite_peek.txt")
    Log ("  wrote sqlite_peek.txt")
}

# --------------------------------------------------------------- log digest
Log ""
Log "--- log digest ---"
$logDir = Join-Path $dataDir "logs"
if (Test-Path $logDir) {
    Get-ChildItem $logDir -Recurse -File -ErrorAction SilentlyContinue | ForEach-Object {
        Log ("  " + $_.Name + "  " + $_.Length + " bytes  " + $_.LastWriteTime)
    }
} else {
    Log "  no logs copied"
}

# ------------------------------------------------------------------ wrap up
Log ""
Log "=== NEXT STEP ==="
Log "Zip the folder below and bring it back to the developer machine."
Log ("  " + $outRoot)

$report | Set-Content (Join-Path $outRoot "00_collect_log.txt") -Encoding UTF8

$zip = $outRoot + ".zip"
if (Test-Path $zip) { Remove-Item $zip -Force }
try {
    Compress-Archive -Path (Join-Path $outRoot "*") -DestinationPath $zip -Force
    Write-Host ""
    Write-Host ("ZIP READY : " + $zip) -ForegroundColor Green
} catch {
    Write-Host ("Zip failed: " + $_.Exception.Message) -ForegroundColor Yellow
}

Write-Host ""
Write-Host "Remember: this script only READ and COPIED. Nothing was changed." -ForegroundColor Cyan
