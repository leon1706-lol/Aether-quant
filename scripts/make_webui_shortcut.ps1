<#
.SYNOPSIS
Puts an "Aether Quant" shortcut on the Desktop that opens the web UI like an app (scripts/aq_webui_app.ps1).

.DESCRIPTION
The shortcut runs the launcher hidden, so no console window shows. Its icon is drawn here (a rounded square with an A)
into %LOCALAPPDATA%\AetherQuant, so no binary file is tracked. Run it again to refresh the shortcut after moving the project.

    powershell -File scripts/make_webui_shortcut.ps1
#>
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$launcher = Join-Path $PSScriptRoot "aq_webui_app.ps1"
$dataDir = Join-Path $env:LOCALAPPDATA "AetherQuant"
$icon = Join-Path $dataDir "aq.ico"
New-Item -ItemType Directory -Force $dataDir | Out-Null

Add-Type -AssemblyName System.Drawing
$size = 256
$bitmap = New-Object System.Drawing.Bitmap $size, $size
$g = [System.Drawing.Graphics]::FromImage($bitmap)
$g.SmoothingMode = "AntiAlias"
$g.TextRenderingHint = "AntiAlias"
$g.Clear([System.Drawing.Color]::Transparent)
$path = New-Object System.Drawing.Drawing2D.GraphicsPath
$r = 56; $d = $r * 2; $m = 8; $w = $size - 2 * $m
$path.AddArc($m, $m, $d, $d, 180, 90); $path.AddArc($m + $w - $d, $m, $d, $d, 270, 90)
$path.AddArc($m + $w - $d, $m + $w - $d, $d, $d, 0, 90); $path.AddArc($m, $m + $w - $d, $d, $d, 90, 90); $path.CloseFigure()
$brush = New-Object System.Drawing.Drawing2D.LinearGradientBrush ([System.Drawing.Point]::new(0, 0)), ([System.Drawing.Point]::new($size, $size)), ([System.Drawing.Color]::FromArgb(255, 26, 26, 26)), ([System.Drawing.Color]::FromArgb(255, 36, 150, 237))
$g.FillPath($brush, $path)
$font = New-Object System.Drawing.Font "Segoe UI", 140, ([System.Drawing.FontStyle]::Bold), ([System.Drawing.GraphicsUnit]::Pixel)
$format = New-Object System.Drawing.StringFormat
$format.Alignment = "Center"; $format.LineAlignment = "Center"
$g.DrawString("A", $font, [System.Drawing.Brushes]::White, [System.Drawing.RectangleF]::new(0, 6, $size, $size), $format)
$g.Dispose()

# an .ico that holds the 256 px PNG (Windows Vista and later read it)
$stream = New-Object System.IO.MemoryStream
$bitmap.Save($stream, [System.Drawing.Imaging.ImageFormat]::Png)
$png = $stream.ToArray()
$file = [System.IO.File]::Create($icon)
$writer = New-Object System.IO.BinaryWriter $file
$writer.Write([uint16]0); $writer.Write([uint16]1); $writer.Write([uint16]1)
$writer.Write([byte]0); $writer.Write([byte]0); $writer.Write([byte]0); $writer.Write([byte]0)
$writer.Write([uint16]1); $writer.Write([uint16]32); $writer.Write([uint32]$png.Length); $writer.Write([uint32]22)
$writer.Write($png)
$writer.Close(); $bitmap.Dispose()

$desktop = [Environment]::GetFolderPath("Desktop")
$link = Join-Path $desktop "Aether Quant.lnk"
$shell = New-Object -ComObject WScript.Shell
$shortcut = $shell.CreateShortcut($link)
$shortcut.TargetPath = Join-Path $env:SystemRoot "System32\WindowsPowerShell\v1.0\powershell.exe"
$shortcut.Arguments = "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$launcher`""
$shortcut.WorkingDirectory = $root
$shortcut.IconLocation = $icon
$shortcut.Description = "Aether Quant web UI"
$shortcut.Save()
Write-Host "shortcut: $link"
