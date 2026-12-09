# 4-player aim alignment test (hybrid 4P view).
# Starts mission 1 in 4P hybrid mode with a chosen shadow size / upscaler, parks the mouse at fixed spots,
# fires, and saves screenshots + the loader log. Pass = the log shows "hybrid view: mission" once the
# mission runs, and in the shots the tracers/impacts sit under the crosshair.
# Usage (PowerShell):  .\aim4p_run.ps1 -Shadow 2048 -Upscaler off -Tag deck
param([int]$Shadow = 2048, [string]$Upscaler = 'off', [string]$Tag = 'run', [string]$Exe = '')
$root = 'F:\Halo Fireteam Raven (3.11)(2018)[Raw Thrills][TP]'
if (-not $Exe) { $Exe = "$root\github_staging\openraven\win\ravenloader.exe" }
$out  = "$root\test_irt\aim4p_$Tag"
New-Item -ItemType Directory -Force -Path $out | Out-Null
Remove-Item "$out\*" -ErrorAction SilentlyContinue
# own ini: defaults + the settings under test
$ini = "$out\graphics.ini"
Get-Content -LiteralPath "$root\github_staging\openraven\graphics.default.ini" |
  ForEach-Object { $_ -replace '^SHADOW_SIZE\s*=.*', "SHADOW_SIZE = $Shadow" -replace '^STATIC_SHADOW_SIZE\s*=.*', "STATIC_SHADOW_SIZE = $Shadow" -replace '^UPSCALER\s*=.*', "UPSCALER = $Upscaler" } |
  Set-Content -LiteralPath $ini -Encoding ascii
Remove-Item Env:RIO2PAD_REPLAY,Env:RIO2PAD_RECORD,Env:RAVEN_COOP,Env:RAVEN_VPTRACE,Env:RAVEN_HUDDUMP -ErrorAction SilentlyContinue
$env:RAVENGFX_CONF = $ini
$env:RAVEN_WINDOWED = '1'; $env:RAVEN_NOAUDIO = '1'
$env:RIO2PAD_PLAYERS = '4'; $env:RAVEN_WIDE4 = 'hybrid'
$env:RAVEN_LOG = "$out\log.txt"
Start-Process $Exe -ArgumentList "`"$root`"" | Out-Null
Add-Type -TypeDefinition @"
using System; using System.Runtime.InteropServices;
public class MW {
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool ClientToScreen(IntPtr h, ref PT p);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void keybd_event(byte k, byte s, int f, IntPtr e);
  [DllImport("user32.dll")] public static extern void mouse_event(int f, int dx, int dy, int d, IntPtr e);
  public struct RECT { public int L, T, R, B; }
  public struct PT { public int X, Y; }
}
"@ -ErrorAction SilentlyContinue
[MW]::SetProcessDPIAware() | Out-Null
Add-Type -AssemblyName System.Drawing
function Log($s) { Add-Content -LiteralPath "$out\status.txt" ((Get-Date).ToString('HH:mm:ss') + ' ' + $s) }
function Shot($name) {
  $bmp = New-Object System.Drawing.Bitmap $script:cw, $script:ch; $g = [System.Drawing.Graphics]::FromImage($bmp)
  $g.CopyFromScreen($script:o.X, $script:o.Y, 0, 0, $bmp.Size); $bmp.Save("$out\$name.jpg", [System.Drawing.Imaging.ImageFormat]::Jpeg); $g.Dispose(); $bmp.Dispose() }
function Key($vk) { [MW]::keybd_event($vk,0,0,[IntPtr]::Zero); Start-Sleep -Milliseconds 150; [MW]::keybd_event($vk,0,2,[IntPtr]::Zero); Start-Sleep -Milliseconds 400 }
function MoveTo($fx, $fy) { [MW]::SetCursorPos([int]($script:o.X + $script:cw * $fx), [int]($script:o.Y + $script:ch * $fy)) | Out-Null; Start-Sleep -Milliseconds 150
  [MW]::SetCursorPos([int]($script:o.X + $script:cw * $fx) + 1, [int]($script:o.Y + $script:ch * $fy)) | Out-Null; Start-Sleep -Milliseconds 300 }
function Click($fx, $fy) { MoveTo $fx $fy; [MW]::mouse_event(2,0,0,0,[IntPtr]::Zero); Start-Sleep -Milliseconds 200; [MW]::mouse_event(4,0,0,0,[IntPtr]::Zero); Start-Sleep -Milliseconds 300 }
Start-Sleep 30
$p = Get-Process ravenloader | ? { $_.MainWindowHandle -ne 0 } | select -First 1
$h = $p.MainWindowHandle
[MW]::SetForegroundWindow($h) | Out-Null
$r = New-Object MW+RECT; [MW]::GetClientRect($h, [ref]$r) | Out-Null
$script:o = New-Object MW+PT; [MW]::ClientToScreen($h, [ref]$script:o) | Out-Null
$script:cw = $r.R; $script:ch = $r.B
Log "client $($script:cw)x$($script:ch) shadow $Shadow upscaler $Upscaler"
Key 0x0D; Start-Sleep 4
Key 0x0D; Start-Sleep 4
Click 0.5 0.8; Start-Sleep 4; Click 0.12 0.45; Start-Sleep 3
Start-Sleep 8; Key 0x52; Start-Sleep 2; Key 0x52; Start-Sleep 2; Key 0x52; Start-Sleep 6
# aim spots: centre, left, right; hold fire at each and shoot the screen
$spots = @(@(0.5,0.5), @(0.25,0.5), @(0.75,0.5), @(0.5,0.5))
$i = 0
foreach ($s in $spots) {
  MoveTo $s[0] $s[1]
  [MW]::mouse_event(2,0,0,0,[IntPtr]::Zero)
  for ($k = 0; $k -lt 4; $k++) { Start-Sleep -Milliseconds 350; Shot ('s{0}_{1}_{2}' -f $i, [int]($s[0]*100), $k) }
  [MW]::mouse_event(4,0,0,0,[IntPtr]::Zero); Start-Sleep 1; $i++
}
Stop-Process -Name ravenloader -Force -ErrorAction SilentlyContinue
Start-Sleep 1
$views = Select-String -LiteralPath "$out\log.txt" -Pattern 'hybrid view' | % { $_.Line }
$views | Set-Content -LiteralPath "$out\views.txt"
$mission = ($views | ? { $_ -match 'mission \(full' }).Count
Log "views: $($views.Count) mission-view switches: $mission -> $(if ($mission) { 'PASS' } else { 'FAIL (mission never detected: aim is halved)' })"
Log 'done'
