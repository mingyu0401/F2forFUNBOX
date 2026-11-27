# FUNBOX 表情备注助手

Windows 桌面工具：批量解析 FUNBOX（QQ Xposed 模块）Sticker 目录中的表情包，用视觉大模型生成备注名并写入 Config。

界面基于 pywebview（WebView2）+ HTML/CSS/JS，深色主题，适配高 DPI。

表情处理提示词参考了 [MaiBot](https://github.com/Mai-with-u/MaiBot) 的表情包分析功能。

基于 GPL-3.0 协议开源。

## 功能

- 自动扫描 `Storage` 中的 PNG / JPG / GIF / WebP 表情包，并匹配 `Config` 中的条目
- 静态图和动图都支持；动图会抽取关键帧拼接后交给模型理解
- 备注按「识别文字+极简概括+表达标签」拼接：无文字省略文字段，概括是这张表情画了什么的最简描述
- 解析结果自动暂存，重开程序或重新扫描后仍会恢复，不会丢失
- 批量解析，结果可逐条修改，再一键写入 Config
- 列表分页显示，支持数千张表情包；缩略图按页加载，解析中界面保持流畅
- 只修改 `custom_title` 字段；同一个表情包出现在多个包时同步更新
- 写入前自动备份到 `Sticker/ConfigBackup/<时间戳>/`
- 支持 OpenAI 兼容的 `/chat/completions` 视觉模型：手动添加、导入 JSON，或从 MaiBot 的 `host/model_catalog.toml` 导入
- 每个模型可设置思考强度（minimal/low/medium/high/max）与上下文长度，「推荐设置」会读取模型信息自动填入
- 适配高 DPI 屏幕，界面清晰；可最小化或关闭到任务栏托盘，在后台继续解析（设置中开启）
- 退出后不残留后台进程

## 使用

1. 运行 `FUNBOXStickerTagger.exe`
2. 选择 `Sticker` 文件夹（里面包含 `Config` 和 `Storage`）
3. 打开「模型与设置」，添加视觉模型：填写接口地址（例如 `https://example.com/v1`）、API Key、模型 ID，可点「测试连接」确认
4. 回到「表情包」，选择「解析选中」或「解析全部」
5. 检查或修改「新备注」，点击「写入 Config」

## 模型导入格式（JSON）

```json
{
  "models": [
    {
      "name": "Qwen-VL",
      "base_url": "https://example.com/v1",
      "api_key": "sk-...",
      "model": "qwen-vl-max"
    }
  ]
}
```

## 从源码运行 / 构建

```powershell
pip install -r requirements.txt
python webapp.py
```

```powershell
powershell -ExecutionPolicy Bypass -File build.ps1
```

构建产物位于 `dist/FUNBOXStickerTagger/`（目录版，整个文件夹一起复制使用；需要系统已安装 WebView2 Runtime，Windows 11 自带）。
