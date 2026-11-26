$ErrorActionPreference = "Stop"
Set-Location $PSScriptRoot

python -m pip install -r requirements.txt
python -c "import PyInstaller" 2>$null
if (-not $?) {
    python -m pip install pyinstaller
}

python -m PyInstaller --noconfirm --clean --onefile --windowed `
    --name FUNBOXStickerTagger `
    --icon "assets\icon.ico" `
    --add-data "assets;assets" `
    --hidden-import pystray `
    --hidden-import pystray._util.win32 `
    app.py

Write-Host ""
Write-Host "构建完成：$PSScriptRoot\dist\FUNBOXStickerTagger.exe"
