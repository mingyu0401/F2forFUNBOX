"""表情包图片预处理、视觉模型调用与结果解析。"""

from __future__ import annotations

import base64
import io
import json
import re
import time
from dataclasses import dataclass
from pathlib import Path

import requests
from PIL import Image, ImageChops, ImageDraw, ImageFont, ImageOps, ImageSequence

PROMPT_RULES = """你是表情包标注助手。请分析这张表情包图片，并严格遵守以下规则：
1. 如果图片中清晰可见文字，把文字提取到 text 字段。只提取图中真实出现的文字，不要猜测、不要翻译、不要补充；文字过长时保留最有代表性的部分，最多 20 个字。没有任何文字时，text 必须是空字符串 ""。
2. 用 2~8 个字给这张表情包一个极简概括（summarize 字段），按以下优先级：
   ① 如果能有80%以上的把握认出图中的角色、人物或知名形象（动漫、游戏、影视、网络梗等），直接填角色名，
      例如“初音未来”“丰川祥子”“橘雪莉”“猫咪表情包”；
   ② 如果只有80%以下的把握确认角色，就写它画的是什么、最醒目的特征或主体，例如“蓝发笑脸”“一只猫”“锤桌”。
   不要写完整句子，不要复述图中的文字。不要加“角色”“动漫人物”这类修饰词。
3. 把图片表达的情绪、语气或使用场景概括为 2~5 个简短的中文标签，放入 expression 字段，以中文逗号“，”分隔。不要复述文字内容，不要写解释。
4. 只输出一个 JSON 对象，不要 Markdown 代码块，不要输出任何额外文字。格式如下：
{"text": "图片中的文字", "summarize": "极简概括", "expression": "标签1，标签2"}"""

PROMPT_STATIC = PROMPT_RULES
ANIMATED_PREFIX = "这张图片由动图的多个关键帧横向拼接而成，请综合所有帧理解。\n\n"
PROMPT_ANIMATED = ANIMATED_PREFIX + PROMPT_RULES


def build_prompt(custom: str, is_animated: bool) -> str:
    """自定义提示词只替换规则正文，动图前缀由程序自动加，避免用户漏写。"""
    rules = (custom or "").strip() or PROMPT_RULES
    return ANIMATED_PREFIX + rules if is_animated else rules

_EMPTY_VALUES = {"", "无", "没有", "none", "null", "无文字", "无明显文字", "n/a", "na"}


class VisionError(Exception):
    """视觉模型调用或返回解析错误。"""


@dataclass
class AnalysisResult:
    text: str
    summarize: str
    expression: str
    title: str
    raw: str
    is_animated: bool
    frame_count: int
    width: int
    height: int
    image_format: str


def _to_rgb(image: Image.Image) -> Image.Image:
    if image.mode in ("RGBA", "LA") or (image.mode == "P" and "transparency" in image.info):
        rgba = image.convert("RGBA")
        background = Image.new("RGB", rgba.size, (255, 255, 255))
        background.paste(rgba, mask=rgba.getchannel("A"))
        return background
    return image.convert("RGB")


def _mse(a: Image.Image, b: Image.Image) -> float:
    diff = ImageChops.difference(a, b)
    histogram = diff.histogram()
    total = 0
    for index, count in enumerate(histogram):
        total += count * (index % 256) ** 2
    pixels = a.width * a.height * 3
    return total / pixels if pixels else 0.0


def gif_to_collage(
    image: Image.Image,
    max_frames: int = 15,
    similarity_threshold: float = 1000.0,
    frame_height: int = 200,
) -> tuple[Image.Image, int]:
    """按 MaiBot 的做法抽取关键帧并横向拼接，返回 (拼接图, 使用的帧数)。"""
    selected: list[Image.Image] = []
    last_selected: Image.Image | None = None
    total_frames = getattr(image, "n_frames", 1)

    for index, frame in enumerate(ImageSequence.Iterator(image)):
        rgb = _to_rgb(frame)
        if last_selected is None:
            selected.append(rgb.copy())
            last_selected = rgb
        elif _mse(last_selected, rgb) > similarity_threshold:
            selected.append(rgb.copy())
            last_selected = rgb
            if len(selected) >= max_frames:
                break
        if index == 0 and total_frames == 1:
            break

    if not selected:
        image.seek(0)
        selected = [_to_rgb(image).copy()]

    first = selected[0]
    if first.height <= 0:
        raise VisionError("图片高度为 0，无法处理。")
    target_width = max(1, round(frame_height * first.width / first.height))
    resized = [frame.resize((target_width, frame_height), Image.LANCZOS) for frame in selected]
    collage = Image.new("RGB", (target_width * len(resized), frame_height), (255, 255, 255))
    for index, frame in enumerate(resized):
        collage.paste(frame, (index * target_width, 0))
    return collage, len(resized)


def _encode_jpeg(image: Image.Image, quality: int = 88) -> bytes:
    buffer = io.BytesIO()
    image.save(buffer, format="JPEG", quality=quality)
    return buffer.getvalue()


def prepare_image(path: str | Path, max_side: int = 1568) -> tuple[bytes, bool, int, int, int, str]:
    """把任意格式表情包转成适合视觉模型输入的 JPEG。

    返回 (jpeg 字节, 是否多帧, 帧数, 原始宽, 原始高, 格式)。
    """
    try:
        data = Path(path).read_bytes()
    except OSError as exc:
        raise VisionError(f"无法读取图片：{exc}") from exc
    try:
        with Image.open(io.BytesIO(data)) as image:
            image_format = (image.format or "").upper() or "UNKNOWN"
            try:
                image.seek(0)
            except EOFError:
                pass
            original_size = image.size
            try:
                frame_count = int(getattr(image, "n_frames", 1))
            except Exception:
                frame_count = 1
            is_animated = frame_count > 1
            if is_animated:
                collage, used_frames = gif_to_collage(image)
                return (
                    _encode_jpeg(collage),
                    True,
                    used_frames,
                    original_size[0],
                    original_size[1],
                    image_format,
                )
            rgb = _to_rgb(ImageOps.exif_transpose(image))
            if max(rgb.size) > max_side:
                rgb.thumbnail((max_side, max_side), Image.LANCZOS)
            return (
                _encode_jpeg(rgb),
                False,
                frame_count,
                original_size[0],
                original_size[1],
                image_format,
            )
    except VisionError:
        raise
    except Exception as exc:
        raise VisionError(f"无法解析图片（{Path(path).name}）：{exc}") from exc


def _data_url(jpeg_bytes: bytes) -> str:
    return "data:image/jpeg;base64," + base64.b64encode(jpeg_bytes).decode("ascii")


def _chat_url(base_url: str) -> str:
    url = (base_url or "").strip().rstrip("/")
    if not url:
        raise VisionError("接口地址为空。")
    if not re.match(r"^https?://", url, re.I):
        raise VisionError("接口地址必须以 http:// 或 https:// 开头。")
    if url.endswith("/chat/completions"):
        return url
    return url + "/chat/completions"


def _response_error(response: requests.Response) -> str:
    try:
        data = response.json()
    except Exception:
        return (response.text or "").strip()[:400] or f"HTTP {response.status_code}"
    error = data.get("error") if isinstance(data, dict) else None
    if isinstance(error, dict):
        message = error.get("message") or error.get("code")
    else:
        message = error
    if not message and isinstance(data, dict):
        message = data.get("message") or data.get("detail")
    return str(message or f"HTTP {response.status_code}")[:400]


def chat_completion(
    model: dict,
    messages: list[dict],
    timeout: int = 120,
    max_tokens: int = 400,
) -> str:
    url = _chat_url(str(model.get("base_url") or ""))
    model_id = str(model.get("model") or "").strip()
    if not model_id:
        raise VisionError("模型 ID 为空。")
    headers = {"Content-Type": "application/json"}
    api_key = str(model.get("api_key") or "").strip()
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
    payload = {
        "model": model_id,
        "messages": messages,
        "temperature": 0.2,
        "max_tokens": max_tokens,
    }
    reasoning = str(model.get("reasoning") or "").strip()
    if reasoning:
        payload["reasoning"] = {"effort": reasoning}
    context = int(model.get("context") or 0)
    if context > 0:
        payload["context_length"] = context
    try:
        response = requests.post(url, headers=headers, json=payload, timeout=(15, timeout))
    except requests.RequestException as exc:
        raise VisionError(f"请求失败：{exc}") from exc
    if response.status_code >= 400:
        raise VisionError(f"模型返回 HTTP {response.status_code}：{_response_error(response)}")
    try:
        data = response.json()
    except ValueError as exc:
        raise VisionError("模型返回的不是 JSON。") from exc
    choices = data.get("choices") if isinstance(data, dict) else None
    if not isinstance(choices, list) or not choices:
        raise VisionError(f"模型返回缺少 choices：{_response_error(response)}")
    first = choices[0] if isinstance(choices[0], dict) else {}
    message = first.get("message") if isinstance(first.get("message"), dict) else {}
    content = message.get("content")
    if isinstance(content, list):
        parts = []
        for part in content:
            if isinstance(part, dict):
                text = part.get("text")
                if isinstance(text, str):
                    parts.append(text)
            elif isinstance(part, str):
                parts.append(part)
        content = "".join(parts)
    if not isinstance(content, str) or not content.strip():
        # 绝不能拿 reasoning_content 顶替：那是模型的思考过程，
        # 里面有草稿式的片段，会被当成备注写进去。
        legacy = first.get("text")
        content = legacy if isinstance(legacy, str) else ""
    if not content.strip():
        if str(first.get("finish_reason") or "") == "length":
            raise VisionError("输出被截断：思考过程占满了输出上限。请调低思考强度或调大 max_tokens。")
        raise VisionError("模型返回了空内容，可能思考过程占满了输出上限。")
    if str(first.get("finish_reason") or "") == "length" and "{" not in content:
        raise VisionError("输出被截断：思考过程占满了输出上限。请调低思考强度或调大 max_tokens。")
    return content


def _load_font(size: int) -> ImageFont.ImageFont:
    for candidate in (
        Path("C:/Windows/Fonts/msyh.ttc"),
        Path("C:/Windows/Fonts/arial.ttf"),
        Path("C:/Windows/Fonts/segoeui.ttf"),
    ):
        if candidate.is_file():
            try:
                return ImageFont.truetype(str(candidate), size)
            except OSError:
                continue
    return ImageFont.load_default()


def _test_image() -> bytes:
    image = Image.new("RGB", (240, 120), (255, 255, 255))
    draw = ImageDraw.Draw(image)
    draw.text((56, 24), "TEST", fill=(0, 0, 0), font=_load_font(52))
    return _encode_jpeg(image)


def test_model(model: dict, timeout: int = 60) -> tuple[bool, str]:
    """发送一张测试图，确认接口与视觉能力可用。"""
    started = time.monotonic()
    try:
        reply = chat_completion(
            model,
            [
                {
                    "role": "user",
                    "content": [
                        {"type": "text", "text": "请只回复 OK，不要输出其他内容。"},
                        {"type": "image_url", "image_url": {"url": _data_url(_test_image())}},
                    ],
                }
            ],
            timeout=timeout,
            max_tokens=20,
        )
    except VisionError as exc:
        return False, str(exc)
    elapsed = time.monotonic() - started
    return True, f"连接成功（{elapsed:.1f}s）：{reply.strip()[:80]}"


def _clean_text(value, limit: int) -> str:
    text = str(value or "")
    text = text.replace("\u3000", " ")
    text = re.sub(r"[\x00-\x1f\x7f]", " ", text)
    text = re.sub(r"\s+", " ", text).strip()
    text = text.strip('"\'“”「」『』')
    text = text.strip()
    if text.lower() in _EMPTY_VALUES:
        return ""
    return text[:limit].strip()


def _first_value(obj: dict, keys: list[str]):
    for key in keys:
        if key in obj:
            value = obj[key]
            if isinstance(value, (str, list, tuple)):
                return value
    return ""


_ANSWER_KEYS = (
    "text", "ocr", "文字", "识别文字", "words",
    "summarize", "summary", "概括", "极简概括", "描述主体",
    "expression", "emotion", "meaning", "description", "tags",
    "表达", "表达信息", "情绪", "语义",
)


def _find_json_object(text: str) -> dict | None:
    """取最后一个包含答案字段的 JSON 对象。

    模型偶尔会先在正文里写一段草稿 JSON 再给正式答案，
    取最后一个更像是最终结果。
    """
    found = None
    start = text.find("{")
    while start != -1:
        try:
            obj, _ = json.JSONDecoder().raw_decode(text[start:])
            if isinstance(obj, dict) and any(k in obj for k in _ANSWER_KEYS):
                found = obj
        except ValueError:
            pass
        start = text.find("{", start + 1)
    return found


def parse_model_output(raw: str) -> tuple[str, str, str]:
    """从模型输出中提取 (文字, 极简概括, 表达信息)，容忍代码块和少量解释文字。"""
    if not raw or not raw.strip():
        raise VisionError("模型返回了空内容。")
    text = raw.strip()
    text = re.sub(r"^```[a-zA-Z0-9_-]*\s*", "", text)
    text = re.sub(r"\s*```$", "", text).strip()

    obj = _find_json_object(text)
    ocr = ""
    summarize = ""
    expression = ""
    if obj is not None:
        ocr = _first_value(obj, ["text", "ocr", "文字", "识别文字", "words"])
        summarize = _first_value(obj, ["summarize", "summary", "概括", "极简概括", "描述主体"])
        expression = _first_value(
            obj,
            [
                "expression",
                "emotion",
                "meaning",
                "description",
                "tags",
                "表达",
                "表达信息",
                "情绪",
                "语义",
            ],
        )

    if not ocr and not expression:
        match_text = re.search(
            r"(?:识别文字|文字|text|ocr)\s*[:：]\s*[\"“]?([^\"”\n；;}]*)",
            text,
            re.I,
        )
        match_expr = re.search(
            r"(?:表达信息|表达|情绪|expression|emotion)\s*[:：]\s*[\"“]?([^\"”\n；;}]*)",
            text,
            re.I,
        )
        if match_text:
            ocr = match_text.group(1)
        if match_expr:
            expression = match_expr.group(1)

    if isinstance(ocr, (list, tuple)):
        ocr = " ".join(str(item) for item in ocr if str(item).strip())
    if isinstance(summarize, (list, tuple)):
        summarize = "".join(str(item) for item in summarize if str(item).strip())
    if isinstance(expression, (list, tuple)):
        expression = "，".join(str(item) for item in expression if str(item).strip())

    ocr = _clean_text(ocr, 20)
    summarize = _clean_text(summarize, 12)
    expression = _clean_text(expression, 50)

    if not ocr and not expression and not summarize:
        # 宁可报错也不要拿整段解释当备注写进去
        raise VisionError("模型没有按要求返回 JSON（text/summarize/expression）。可调低思考强度或检查提示词。")
    return ocr, summarize, expression


def compose_title(text: str, summarize: str, expression: str, separator: str = "+") -> str:
    """按「文字+极简概括+标签」拼接；缺省的部分跳过。"""
    text = _clean_text(text, 20)
    summarize = _clean_text(summarize, 12)
    expression = _clean_text(expression, 50)
    parts = [part for part in (text, summarize, expression) if part]
    title = separator.join(parts)
    return _clean_text(title, 80)


def analyze_sticker(
    model: dict,
    image_path: str | Path,
    timeout: int = 120,
    max_side: int = 1568,
    separator: str = "+",
    prompt: str = "",
) -> AnalysisResult:
    jpeg, is_animated, frame_count, width, height, image_format = prepare_image(
        image_path, max_side=max_side
    )
    text_prompt = build_prompt(prompt, is_animated)
    raw = chat_completion(
        model,
        [
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": text_prompt},
                    {"type": "image_url", "image_url": {"url": _data_url(jpeg)}},
                ],
            }
        ],
        timeout=timeout,
        # 思考过程也算在输出里，800 在高思考强度下会被吃光导致 JSON truncated
        max_tokens=2000,
    )
    text, summarize, expression = parse_model_output(raw)
    title = compose_title(text, summarize, expression, separator)
    if not title:
        raise VisionError("无法生成有效的备注名。")
    return AnalysisResult(
        text=text,
        summarize=summarize,
        expression=expression,
        title=title,
        raw=raw,
        is_animated=is_animated,
        frame_count=frame_count,
        width=width,
        height=height,
        image_format=image_format,
    )
