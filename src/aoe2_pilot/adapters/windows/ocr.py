"""Read local image text using Windows OCR."""

import json
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory


_READ_LINES = r"""
$ErrorActionPreference = 'Stop'
$encoding = [System.Text.UTF8Encoding]::new($false)
[Console]::InputEncoding = $encoding
[Console]::OutputEncoding = $encoding
Add-Type -AssemblyName System.Runtime.WindowsRuntime

$engineType = [Windows.Media.Ocr.OcrEngine, Windows.Foundation, ContentType=WindowsRuntime]
$engine = $engineType::TryCreateFromUserProfileLanguages()
if ($null -eq $engine) {
    [Console]::Write('[]')
    exit
}

$extension = [System.WindowsRuntimeSystemExtensions].GetMethods() |
    Where-Object { $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
                   $_.GetParameters()[0].ParameterType.Name -eq ('IAsyncOperation' + [char]96 + '1') } |
    Select-Object -First 1
function Receive-Result($operation, [Type] $type) {
    $task = $extension.MakeGenericMethod($type).Invoke($null, @($operation))
    return $task.GetAwaiter().GetResult()
}

$fileType = [Windows.Storage.StorageFile, Windows.Storage, ContentType=WindowsRuntime]
$streamType = [Windows.Storage.Streams.IRandomAccessStream, Windows.Storage.Streams, ContentType=WindowsRuntime]
$access = [Windows.Storage.FileAccessMode, Windows.Storage, ContentType=WindowsRuntime]
$decoderType = [Windows.Graphics.Imaging.BitmapDecoder, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$bitmapType = [Windows.Graphics.Imaging.SoftwareBitmap, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$format = [Windows.Graphics.Imaging.BitmapPixelFormat, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$alpha = [Windows.Graphics.Imaging.BitmapAlphaMode, Windows.Graphics.Imaging, ContentType=WindowsRuntime]
$resultType = [Windows.Media.Ocr.OcrResult, Windows.Foundation, ContentType=WindowsRuntime]

$file = Receive-Result ($fileType::GetFileFromPathAsync([Console]::In.ReadToEnd())) $fileType
$stream = Receive-Result ($file.OpenAsync($access::Read)) $streamType
$decoder = Receive-Result ($decoderType::CreateAsync($stream)) $decoderType
$bitmap = Receive-Result ($decoder.GetSoftwareBitmapAsync($format::Bgra8, $alpha::Ignore)) $bitmapType
$result = Receive-Result ($engine.RecognizeAsync($bitmap)) $resultType
[Console]::Write((ConvertTo-Json -Compress -InputObject @($result.Lines | ForEach-Object Text)))
"""


def read_text_lines(image):
    if sys.platform != "win32":
        return ()
    powershell = Path(os.environ["SystemRoot"]) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"
    with TemporaryDirectory() as directory:
        path = Path(directory) / "ocr.png"
        image.save(path)
        try:
            process = subprocess.run(
                [str(powershell), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", _READ_LINES],
                input=str(path), capture_output=True, encoding="utf-8", timeout=5,
                creationflags=subprocess.CREATE_NO_WINDOW,
            )
        except subprocess.TimeoutExpired as error:
            raise RuntimeError("Windows OCR timed out while reading the game result") from error
    if process.returncode:
        raise RuntimeError("Windows OCR failed while reading the game result")
    return tuple(json.loads(process.stdout))
