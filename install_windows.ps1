# install_windows.ps1: one-command software install for the Hacker Fab Stepper V2 PC.
#
# Paste into PowerShell:
#   powershell -ExecutionPolicy ByPass -c "irm https://raw.githubusercontent.com/hacker-fab/stepper/main/scripts/install_windows.ps1 | iex"
# or, from a clone of the stepper repo:
#   powershell -ExecutionPolicy ByPass -File scripts\install_windows.ps1
#
# What it does (safe to rerun; it skips what is already done):
#   1. Installs Git and uv with winget if they are missing. winget shows their terms; you answer.
#   2. Clones the stepper software to %USERPROFILE%\stepper, or updates it if it is there.
#   3. uv sync: installs Python 3.10 and the packages (about 380 MB the first time).
#   4. Runs scripts/setup_stepper.py: flashes GRBL, writes the stage settings and config.toml.
#   5. Puts a "Hacker Fab Stepper" shortcut on the desktop.
#
# Set STEPPER_DIR to install somewhere else, or STEPPER_REPO to install from a fork.
# Everything runs inside one function, so the script can be piped to iex without
# changing settings in your PowerShell window.

function Install-HackerFabStepper {
    $repo = if ($env:STEPPER_REPO) { $env:STEPPER_REPO } else { 'https://github.com/hacker-fab/stepper' }
    $dir = if ($env:STEPPER_DIR) { $env:STEPPER_DIR } else { Join-Path $HOME 'stepper' }
    $onWindows = $env:OS -eq 'Windows_NT'

    function Step([string]$text) { Write-Host ''; Write-Host "== $text" -ForegroundColor Cyan }
    function Info([string]$text) { Write-Host "   $text" }
    function Have([string]$name) { [bool](Get-Command $name -ErrorAction SilentlyContinue) }

    function Update-SessionPath {
        # winget adds new tools to the saved PATH; copy it into this window too.
        if ($onWindows) {
            $env:Path = [Environment]::GetEnvironmentVariable('Path', 'Machine') + ';' +
                        [Environment]::GetEnvironmentVariable('Path', 'User')
        }
    }

    function Install-Tool([string]$command, [string]$wingetId, [string]$name, [string]$url) {
        if (Have $command) { Info "$name is installed."; return }
        if (-not (Have 'winget')) {
            throw "$name is not installed and winget is not available. Install $name from $url, then run this again."
        }
        Info "Installing $name with winget..."
        winget install --id $wingetId --exact --source winget
        $code = $LASTEXITCODE
        Update-SessionPath
        if (Have $command) { return }
        if ($code -ne 0) { throw "winget could not install $name (exit code $code). Install it from $url, then run this again." }
        throw "$name is installed but this window cannot see it yet. Open a new PowerShell window and run this again."
    }

    Step 'Git and uv'
    Install-Tool 'git' 'Git.Git' 'Git' 'https://git-scm.com/download/win'
    Install-Tool 'uv' 'astral-sh.uv' 'uv' 'https://docs.astral.sh/uv/getting-started/installation/'

    Step "Stepper software in $dir"
    if (Test-Path (Join-Path $dir '.git')) {
        git -C $dir pull --ff-only
        if ($LASTEXITCODE -ne 0) { Write-Warning "Could not update $dir (local changes?). Using it as it is." }
    } else {
        git clone $repo $dir
        if ($LASTEXITCODE -ne 0) { throw "Could not clone $repo into $dir." }
    }

    $setupExit = 0
    Push-Location $dir
    try {
        Step 'Python 3.10 and packages (about 380 MB the first time)'
        # --inexact keeps packages you added yourself, such as FLIR's PySpin.
        uv sync --inexact
        if ($LASTEXITCODE -ne 0) { throw 'uv sync failed (see the messages above).' }

        Step 'Stage firmware, camera and config.toml'
        uv run --no-sync scripts/setup_stepper.py --no-next
        $setupExit = $LASTEXITCODE

        Step 'Desktop shortcut'
        if ($onWindows) {
            $shortcutPath = Join-Path ([Environment]::GetFolderPath('Desktop')) 'Hacker Fab Stepper.lnk'
            $shortcut = (New-Object -ComObject WScript.Shell).CreateShortcut($shortcutPath)
            $shortcut.TargetPath = (Get-Command uv).Source
            $shortcut.Arguments = 'run src/gui.py'
            $shortcut.WorkingDirectory = $dir
            $shortcut.Description = 'Hacker Fab lithography stepper GUI'
            $shortcut.Save()
            Info "Hacker Fab Stepper: runs 'uv run src/gui.py' in $dir"
        } else {
            Info "Skipped (Windows only). Start the GUI with: uv run src/gui.py"
        }
    } finally {
        Pop-Location
    }

    Step 'Done'
    if ($setupExit -ne 0) {
        Write-Warning "Setup needs attention (see its summary above). Fix that, then run: cd $dir; uv run scripts/setup_stepper.py"
    }
    Info 'Next: in Windows display settings, extend the displays and set the projector to 1920 x 1080.'
    Info 'Then open "Hacker Fab Stepper" on the desktop.'
}

Install-HackerFabStepper
