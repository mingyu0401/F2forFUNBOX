$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m pip install -r requirements.txt
python -c "import PyInstaller" 2>$null
if (-not $?) {
    python -m pip install pyinstaller
}

$outDir = "C:\Users\Elaina\Downloads\F2forFUNBOXsticker"
if (Test-Path $outDir) {
    Remove-Item $outDir -Recurse -Force -Confirm:$false
}

python -m PyInstaller --noconfirm --clean --onedir --windowed `
    --name FUNBOXStickerTagger `
    --icon "assets\icon.ico" `
    --add-data "assets;assets" `
    --add-data "web;web" `
    --hidden-import pystray `
    --hidden-import pystray._util.win32 `
    --hidden-import webview `
    --hidden-import webview.platforms.edgechromium `
    --collect-all clr_loader `
    --collect-all pythonnet `
    --distpath $outDir `
    webapp.py

Write-Host ""
Write-Host "构建完成：$outDir\FUNBOXStickerTagger\FUNBOXStickerTagger.exe"
