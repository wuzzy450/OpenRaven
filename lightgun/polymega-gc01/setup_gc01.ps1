# One-time set-up for the Polymega GC01 light gun helper (Windows). Started by setup_gc01.bat.
#   1. find Python 3.12 or newer (offers to install it with winget when it is missing)
#   2. make .venv in this folder and install NumPy and OpenCV into it
#   3. run the helper's self-test (simulated gun, nothing is sent)
#   4. check that the gun's camera and serial port are found
#   5. offer to switch OpenRaven to the 2-player cabinet (players = 2 in openraven\graphics.ini)
# Nothing is installed system-wide except Python itself, and only after a yes.
param(
    [switch]$Yes,          # answer yes to the questions (unattended)
    [switch]$SkipPackages  # do not run pip (the packages are already in .venv)
)

$here = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location -LiteralPath $here
$gameRoot = [System.IO.Path]::GetFullPath((Join-Path $here '..\..'))
$venvPy = Join-Path $here '.venv\Scripts\python.exe'
$minMajor = 3
$minMinor = 12

function Say([string]$text) { Write-Host "[GC01] $text" }

function Ask([string]$question) {
    if ($Yes) { return $true }
    $answer = Read-Host "[GC01] $question [y/n]"
    return ($answer -match '^\s*y')
}

# Returns "3.14" style text when the command is a usable Python, else $null.
function Get-PythonVersion([string]$exe, [string[]]$exeArgs) {
    if (-not (Get-Command $exe -ErrorAction SilentlyContinue)) { return $null }
    try {
        $out = & $exe @exeArgs -c "import sys; print('%d.%d' % sys.version_info[:2])" 2>$null
    } catch {
        return $null
    }
    if ($LASTEXITCODE -ne 0 -or -not $out) { return $null }
    $text = ([string]($out | Select-Object -Last 1)).Trim()
    if ($text -notmatch '^(\d+)\.(\d+)$') { return $null }
    $major = [int]$Matches[1]
    $minor = [int]$Matches[2]
    if ($major -gt $minMajor -or ($major -eq $minMajor -and $minor -ge $minMinor)) { return $text }
    return $null
}

Say "Polymega GC01 light gun helper: set-up"
Say "Folder: $here"

# ---- 1. Python --------------------------------------------------------------------------------
$pyExe = $null
$pyArgs = @()
if (Test-Path -LiteralPath $venvPy) {
    Say "Step 1 of 5: Python environment already present (.venv)."
} else {
    $found = Get-PythonVersion 'py' @('-3')
    if ($found) {
        $pyExe = 'py'
        $pyArgs = @('-3')
    } else {
        $found = Get-PythonVersion 'python' @()
        if ($found) { $pyExe = 'python' }
    }
    if (-not $pyExe) {
        Say "Step 1 of 5: Python $minMajor.$minMinor or newer was not found."
        if (Get-Command winget -ErrorAction SilentlyContinue) {
            if (Ask "Install Python 3.14 now with winget (from python.org, about 30 MB)?") {
                winget install -e --id Python.Python.3.14
                Say "When the installer has finished, close this window and run setup_gc01.bat again."
                exit 2
            }
        }
        Say "Install Python from https://www.python.org/downloads/ (tick 'Add python.exe to PATH'),"
        Say "then run setup_gc01.bat again."
        exit 1
    }
    Say "Step 1 of 5: found Python $found."

    # ---- 2a. private environment ------------------------------------------------------------
    Say "Step 2 of 5: making the private Python environment in .venv ..."
    & $pyExe @pyArgs -m venv .venv
    if ($LASTEXITCODE -ne 0 -or -not (Test-Path -LiteralPath $venvPy)) {
        Say "Could not make .venv. Is this folder writable?"
        exit 1
    }
}

# ---- 2b. packages -----------------------------------------------------------------------------
if ($SkipPackages) {
    Say "Step 2 of 5: packages skipped (-SkipPackages)."
} else {
    Say "Step 2 of 5: installing NumPy and OpenCV into .venv (downloads from pypi.org) ..."
    & $venvPy -m pip install --disable-pip-version-check -r requirements.txt
    if ($LASTEXITCODE -ne 0) {
        Say "pip could not install the packages. Check the internet connection and run setup_gc01.bat again."
        exit 1
    }
}

# ---- 3. self-test -----------------------------------------------------------------------------
Say "Step 3 of 5: self-test with a simulated gun (takes a few seconds, nothing is sent to the PC) ..."
& $venvPy gundriver.py --profile profiles\openraven.json --selftest
if ($LASTEXITCODE -ne 0) {
    Say "The self-test did not pass. Please report the lines above."
    exit 1
}

# ---- 4. the gun -------------------------------------------------------------------------------
Say "Step 4 of 5: looking for the gun ..."
& $venvPy gundriver.py --check
$gunFound = ($LASTEXITCODE -eq 0)
if (-not $gunFound) {
    Say "The gun was not found. Plug it in and wait a minute the first time (Windows installs two"
    Say "drivers), then start play_with_gc01.bat: it checks again. The rest of set-up is done."
}

# ---- 5. 2-player cabinet ----------------------------------------------------------------------
$ini = Join-Path $gameRoot 'openraven\graphics.ini'
if (-not (Test-Path -LiteralPath $ini)) {
    Say "Step 5 of 5: OpenRaven has no settings file yet (it is made the first time the game starts)."
    Say "After the first start, set F1 > Cabinet > Players to 2, or run setup_gc01.bat again."
} else {
    $text = [System.IO.File]::ReadAllText($ini)
    if ($text -match '(?m)^[ \t]*players[ \t]*=[ \t]*2[ \t]*\r?$') {
        Say "Step 5 of 5: OpenRaven is already set to the 2-player cabinet."
    } elseif (Ask "Step 5 of 5: switch OpenRaven to the 2-player cabinet (recommended with one gun)?") {
        $newline = "`n"
        if ($text.Contains("`r`n")) { $newline = "`r`n" }
        if ($text -match '(?m)^[ \t]*players[ \t]*=') {
            $text = [regex]::Replace($text, '(?m)^[ \t]*players[ \t]*=[^\r\n]*', 'players = 2')
        } else {
            if ($text.Length -gt 0 -and -not $text.EndsWith("`n")) { $text += $newline }
            $text += "players = 2" + $newline
        }
        [System.IO.File]::WriteAllText($ini, $text, (New-Object System.Text.UTF8Encoding($false)))
        Say "Set players = 2 in openraven\graphics.ini. (F1 > Cabinet > Players changes it back.)"
    } else {
        Say "Left as it is. You can change it in the game: F1 > Cabinet > Players."
    }
}

Write-Host ""
if ($gunFound) {
    Say "Set-up is done. Double-click play_with_gc01.bat to calibrate and play."
} else {
    Say "Set-up is done except for the gun. Plug it in, then double-click play_with_gc01.bat."
}
exit 0
