# 忆桥的双拱与日光。所有几何坐标按 256 方格绘制，不依赖字体、图片或外部资源。
param([switch] $Check)
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Drawing
$root = Split-Path $PSScriptRoot -Parent
$path = Join-Path $root 'memhub\web_assets\icon.ico'

function New-BridgeLayer([int]$Size) {
    $side = $Size * 4
    $bitmap = [Drawing.Bitmap]::new($side, $side)
    $final = [Drawing.Bitmap]::new($Size, $Size)
    $g = [Drawing.Graphics]::FromImage($bitmap)
    $out = [Drawing.Graphics]::FromImage($final)
    $stream = [IO.MemoryStream]::new()
    $shape = [Drawing.Drawing2D.GraphicsPath]::new()
    $bg = [Drawing.Drawing2D.LinearGradientBrush]::new(
        [Drawing.Point]::new(28,0), [Drawing.Point]::new(195,256),
        [Drawing.Color]::FromArgb(40,124,255), [Drawing.Color]::FromArgb(30,38,158))
    $aqua = [Drawing.Drawing2D.LinearGradientBrush]::new(
        [Drawing.Point]::new(127,66), [Drawing.Point]::new(152,221),
        [Drawing.Color]::FromArgb(185,255,253), [Drawing.Color]::FromArgb(62,233,229))
    $sun = [Drawing.SolidBrush]::new([Drawing.Color]::FromArgb(255,211,102))
    $width = if ($Size -le 24) { 32 } else { 27 }
    $left = [Drawing.Pen]::new([Drawing.Color]::White, $width)
    $right = [Drawing.Pen]::new($aqua, $width)
    $water = [Drawing.Pen]::new($aqua, 11)
    try {
        $g.SmoothingMode = 'AntiAlias'
        $g.ScaleTransform($side / 256.0, $side / 256.0)
        $shape.AddArc(4,4,114,114,180,90)
        $shape.AddArc(138,4,114,114,270,90)
        $shape.AddArc(138,138,114,114,0,90)
        $shape.AddArc(4,138,114,114,90,90)
        $shape.CloseFigure()
        $g.FillPath($bg, $shape)
        foreach ($pen in $left,$right,$water) {
            $pen.StartCap = $pen.EndCap = [Drawing.Drawing2D.LineCap]::Round
        }
        $g.FillEllipse($sun, 108,36,40,40)
        $g.DrawBezier($right, 128,164, 140,60, 213,60, 213,169)
        $g.DrawBezier($left, 43,169, 43,60, 116,60, 128,164)
        if ($Size -gt 24) {
            $g.DrawBezier($water, 68,199, 107,184, 149,216, 188,198)
        }
        $out.InterpolationMode = 'HighQualityBicubic'
        $out.PixelOffsetMode = 'HighQuality'
        $out.DrawImage($bitmap, 0,0,$Size,$Size)
        $final.Save($stream, [Drawing.Imaging.ImageFormat]::Png)
        return ,$stream.ToArray()
    } finally {
        foreach ($resource in $water,$left,$right,$sun,$bg,$aqua,$shape,$g,$out,$bitmap,$final,$stream) {
            $resource.Dispose()
        }
    }
}
$sizes = 16,20,24,32,40,48,64,96,128,256
$bytes = [IO.MemoryStream]::new()
$writer = [IO.BinaryWriter]::new($bytes)
try {
    $writer.Write([uint16]0)
    $writer.Write([uint16]1)
    $writer.Write([uint16]$sizes.Count)
    $offset = 6 + 16 * $sizes.Count
    $layers = foreach ($size in $sizes) {
        $data = New-BridgeLayer $size
        $writer.Write([byte]($size % 256))
        $writer.Write([byte]($size % 256))
        $writer.Write([uint16]0)
        $writer.Write([uint16]1)
        $writer.Write([uint16]32)
        $writer.Write([uint32]$data.Length)
        $writer.Write([uint32]$offset)
        $offset += $data.Length
        ,$data
    }
    foreach ($layer in $layers) { $writer.Write([byte[]]$layer) }
    $writer.Flush()
    $ico = $bytes.ToArray()
    $hash = [Convert]::ToHexString([Security.Cryptography.SHA256]::HashData($ico))
    if ($Check) {
        if ((Get-FileHash -LiteralPath $path).Hash -ne $hash) { throw '图标与绘制结果不同' }
    } else {
        [IO.File]::WriteAllBytes($path, $ico)
    }
    Write-Output "$($sizes.Count) PNG layers, SHA256 $hash"
} finally {
    $writer.Dispose()
    $bytes.Dispose()
}

