param(
    [string]$OutExe = "$env:USERPROFILE\Desktop\Jarvis.exe",
    [switch]$SkipStartupShortcut
)

$ErrorActionPreference = "Stop"

$LauncherDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectDir = Split-Path -Parent $LauncherDir
$PythonExe = Join-Path $ProjectDir ".venv\Scripts\python.exe"
$IconScript = Join-Path $LauncherDir "generate_icon.py"
$IconFile = Join-Path $LauncherDir "jarvis.ico"
$SourceFile = Join-Path $LauncherDir "JarvisLauncher.cs"
$CscExe = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"

if (-not (Test-Path $CscExe)) {
    throw "C# compiler not found at $CscExe"
}

Write-Host "[1/3] Generating Jarvis icon..."
& $PythonExe $IconScript

Write-Host "[2/3] Compiling native Windows executable -> $OutExe"
$runningJarvis = Get-Process -Name "Jarvis" -ErrorAction SilentlyContinue
if ($runningJarvis) {
    Write-Host "      Stopping running Jarvis.exe before updating..."
    $runningJarvis | Stop-Process -Force -ErrorAction SilentlyContinue
    Start-Sleep -Milliseconds 400
}
$OutParent = Split-Path -Parent $OutExe
if ($OutParent -and -not (Test-Path $OutParent)) {
    New-Item -ItemType Directory -Force -Path $OutParent | Out-Null
}

& $CscExe `
    /nologo `
    /target:winexe `
    /optimize+ `
    /platform:x64 `
    /win32icon:"$IconFile" `
    /out:"$OutExe" `
    /r:System.Windows.Forms.dll `
    /r:System.Drawing.dll `
    /r:System.Runtime.Serialization.dll `
    /r:System.Xml.dll `
    "$SourceFile"

if ($LASTEXITCODE -ne 0) {
    throw "csc.exe compilation failed with exit code $LASTEXITCODE"
}

$exeInfo = Get-Item $OutExe
Write-Host ("      Built {0} ({1:N1} KB)" -f $exeInfo.FullName, ($exeInfo.Length / 1KB))

if (-not $SkipStartupShortcut) {
    Write-Host "[3/3] Registering Windows Startup popup shortcut..."
    $StartupDir = Join-Path $env:APPDATA "Microsoft\Windows\Start Menu\Programs\Startup"
    $ShortcutPath = Join-Path $StartupDir "JarvisStartup.lnk"

    $WshShell = New-Object -ComObject WScript.Shell
    $Shortcut = $WshShell.CreateShortcut($ShortcutPath)
    $Shortcut.TargetPath = $OutExe
    $Shortcut.Arguments = "--wake-mode --delay 3"
    $Shortcut.WorkingDirectory = $ProjectDir
    $Shortcut.IconLocation = "$OutExe,0"
    $Shortcut.Description = "Lance Jarvis directement en veille silencieuse au demarrage de Windows (sans pop-up)."
    $Shortcut.Save()

    Write-Host "      Startup shortcut installed -> $ShortcutPath"
} else {
    Write-Host "[3/3] Skipped Startup shortcut (--SkipStartupShortcut)."
}

Write-Host "Done!"
