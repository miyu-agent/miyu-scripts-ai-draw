#!/usr/bin/env python3
# Display name: AI drawing
# 显示名称：AI 生图
# Description: Draw a picture from a text prompt with the configured image model, optionally starting from reference images. The image is saved into the user's Pictures (the script cache where Pictures is not given) and attached for you to see.
# 描述：照文字画一张图，可以带参考图；存进用户的图片目录（没有的会话存进脚本缓存），附上给 AI 看，要给人看用 show。
# Timeout: 660
# Parameters:
# {"type": "object", "properties": {
#   "prompt": {"type": "string", "description": "What to draw."},
#   "reference_images": {"type": "array", "items": {"type": "string"}, "description": "Images to draw from, at most 8: local file paths or http(s) URLs."},
#   "aspect_ratio": {"type": "string", "enum": ["auto", "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9"], "description": "Default: the one set for this package."},
#   "resolution": {"type": "string", "enum": ["1K", "2K", "4K"], "description": "Only RightCode draws above 1K. Default: the one set for this package."}
# }, "required": ["prompt"]}
import base64
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import struct
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid

MAX_REFERENCES = 8
MAX_REFERENCE_BYTES = 20 << 20
# 2048×2048 的 PNG 常见 3-8 MB，留四倍余量；图在哪由服务说了算，不设上限就是对面说多少收多少
MAX_RESULT_BYTES = 32 << 20
MAX_ERROR_BYTES = 64 << 10
REFERENCE_TIMEOUT = 20
ATTACH_BYTES = 5 << 20
ATTACH_SIDE = 8000
KEEP_CACHED = 20

ASPECTS = ("auto", "1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")
RESOLUTIONS = ("1K", "2K", "4K")

# Proxies in fake-IP mode (Clash and friends) answer every name from this range.
FAKE_IP = ipaddress.ip_network("198.18.0.0/15")

# RightCode 的 OpenAI 系模型按像素给尺寸：宽高都是 16 的倍数、不超过 3840，总像素 655,360–8,294,400。
# 三档清晰度按总像素取：1K ≈ 1024²，2K ≈ 2048²，4K = 3840×2160。
RIGHTCODE_PIXELS = {"1K": 1024 * 1024, "2K": 2048 * 2048, "4K": 3840 * 2160}
RIGHTCODE_MIN_PIXELS = 655_360
RIGHTCODE_MAX_SIDE = 3840
RIGHTCODE_FAILED = ("failed", "expired", "canceled", "cancelled")
POLL_INTERVAL = 4
POLL_REQUEST_TIMEOUT = 30
SUBMIT_TIMEOUT = 60
PORTRAIT = ("2:3", "3:4", "9:16", "4:5")
LANDSCAPE = ("3:2", "16:9", "4:3", "5:4", "21:9")


def fail(message):
    print(f"错误：{message}")
    sys.exit(1)


def progress(text):
    print(f"miyu-progress: {text}", file=sys.stderr, flush=True)


# --------------------------------------------------------------------------
# settings: the package's own items, final values, read at call time
# --------------------------------------------------------------------------

def load_settings():
    raw = os.environ.get("MIYU_SETTINGS_JSON")
    if not raw:
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        fail("MIYU_SETTINGS_JSON 不是 JSON")
    return value if isinstance(value, dict) else {}


def text_setting(settings, key, default=""):
    value = settings.get(key)
    return value.strip() if isinstance(value, str) and value.strip() else default


PROVIDERS = ("openai", "rightcode", "compatible")
PROVIDER_NAMES = {"openai": "OpenAI", "rightcode": "RightCode", "compatible": "其他兼容接口"}
PROVIDER_DEFAULTS = {
    # 供应商: (接口地址, 模型)
    "openai": ("https://api.openai.com/v1", "gpt-image-1"),
    "rightcode": ("https://api.site", "gpt-image-2"),
    "compatible": ("", "gpt-image-1"),
}


def provider_config(settings):
    """Return (provider, base_url, api_key, model) for the chosen provider."""
    provider = text_setting(settings, "provider", "openai")
    if provider not in PROVIDERS:
        fail(f"供应商只认 {'、'.join(PROVIDERS)}，设置里是 {provider}")
    base_default, model_default = PROVIDER_DEFAULTS[provider]
    # OpenAI 官方的地址写死；其余两家的地址在各自那一节里填
    base_url = base_default if provider == "openai" else text_setting(settings, f"{provider}.base_url", base_default)
    return (provider, base_url, text_setting(settings, f"{provider}.api_key"),
            text_setting(settings, f"{provider}.model", model_default))


def endpoint(base_url, path):
    """Append /v1 unless the address already ends in a version segment."""
    base = base_url.rstrip("/")
    if not re.search(r"/v\d+[a-z]*$", urllib.parse.urlsplit(base).path):
        base += "/v1"
    return f"{base}/{path}"


def site_root(base_url):
    """The address without a trailing version segment: RightCode serves /v1 and /v1beta side by side."""
    return re.sub(r"/v\d+[a-z]*$", "", base_url.rstrip("/"))


def is_gpt_image(model):
    return "gpt-image" in model.lower()


def is_gemini(model):
    return model.lower().startswith("gemini")


def rightcode_extended(model):
    """gpt-image-2.5 / 2.6: take quality xhigh and max."""
    return bool(re.match(r"gpt-image-2\.[56]", model.lower()))


def rightcode_gif(model):
    return model.lower().startswith("gpt-image-2.6")


# --------------------------------------------------------------------------
# network: references and returned images only from public addresses
# --------------------------------------------------------------------------

def public_url(url):
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    return bool(public_addresses(parts.hostname, parts.port))


def public_addresses(host, port):
    """Resolve once; return the addresses if every one is public, else []."""
    try:
        infos = socket.getaddrinfo(host, port or None, proto=socket.IPPROTO_TCP)
    except (socket.gaierror, UnicodeError):
        return []
    for info in infos:
        address = ipaddress.ip_address(info[4][0].split("%", 1)[0])
        if address.version == 6 and address.ipv4_mapped:
            address = address.ipv4_mapped
        if not address.is_global and address not in FAKE_IP:
            return []
    return infos


def connect_public(address, timeout, source_address=None):
    # 连的就是刚查过的那个地址，中间不再解析，换了解析也连不到本机、内网
    host, port = address
    infos = public_addresses(host, port)
    if not infos:
        raise OSError(f"not a public address: {host}")
    error = None
    for info in infos:
        try:
            return socket.create_connection(info[4][:2], timeout, source_address)
        except OSError as exc:
            error = exc
    raise error


class PinnedHTTPConnection(http.client.HTTPConnection):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect_public


class PinnedHTTPSConnection(http.client.HTTPSConnection):
    # SNI 和证书核对照旧用主机名，只有建 TCP 连接用查过的地址
    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._create_connection = connect_public


def proxied(req):
    # 走代理时连的是代理、目标由代理解析，照旧连
    return req.has_proxy() or bool(req._tunnel_host)


class PinnedHTTPHandler(urllib.request.HTTPHandler):
    def http_open(self, req):
        return self.do_open(http.client.HTTPConnection if proxied(req) else PinnedHTTPConnection, req)


class PinnedHTTPSHandler(urllib.request.HTTPSHandler):
    def https_open(self, req):
        return self.do_open(http.client.HTTPSConnection if proxied(req) else PinnedHTTPSConnection, req,
                            context=self._context)


class GuardedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        if not public_url(newurl):
            raise urllib.error.URLError(f"redirect to a non-public address: {newurl}")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


GUARDED = urllib.request.build_opener(GuardedRedirect, PinnedHTTPHandler, PinnedHTTPSHandler)
# 接口地址是管理员填的，可以是本机的中转，不查公网
DIRECT = urllib.request.build_opener()


def read_capped(response, limit):
    length = response.headers.get("Content-Length")
    if length and length.isdigit() and int(length) > limit:
        raise ValueError(f"larger than {limit >> 20} MiB")
    data = response.read(limit + 1)
    if len(data) > limit:
        raise ValueError(f"larger than {limit >> 20} MiB")
    return data


def download(url, limit, timeout, trusted_host=""):
    host = (urllib.parse.urlsplit(url).hostname or "").lower()
    opener = DIRECT if trusted_host and host == trusted_host else GUARDED
    if opener is GUARDED and not public_url(url):
        raise urllib.error.URLError(f"not a public address: {url}")
    request = urllib.request.Request(url, headers={"User-Agent": "miyu-ai-draw/0.1", "Accept": "image/*"})
    with opener.open(request, timeout=timeout) as response:
        return read_capped(response, limit)


# --------------------------------------------------------------------------
# image bytes: type and size from the header only
# --------------------------------------------------------------------------

def sniff(data):
    """Return (mime, width, height) for PNG/JPEG/GIF/WebP, or None."""
    if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
        w, h = struct.unpack(">II", data[16:24])
        return "image/png", w, h
    if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
        w, h = struct.unpack("<HH", data[6:10])
        return "image/gif", w, h
    if data[:4] == b"RIFF" and data[8:12] == b"WEBP" and len(data) >= 30:
        chunk = data[12:16]
        if chunk == b"VP8 ":
            w, h = struct.unpack("<HH", data[26:30])
            return "image/webp", w & 0x3FFF, h & 0x3FFF
        if chunk == b"VP8L":
            b = data[21:25]
            w = 1 + (((b[1] & 0x3F) << 8) | b[0])
            h = 1 + (((b[3] & 0x0F) << 10) | (b[2] << 2) | ((b[1] & 0xC0) >> 6))
            return "image/webp", w, h
        if chunk == b"VP8X":
            w = 1 + int.from_bytes(data[24:27], "little")
            h = 1 + int.from_bytes(data[27:30], "little")
            return "image/webp", w, h
        return None
    if data[:2] == b"\xff\xd8":
        i = 2
        while i + 9 < len(data):
            if data[i] != 0xFF:
                i += 1
                continue
            marker = data[i + 1]
            if marker == 0xFF:
                i += 1
                continue
            if marker in (0xD8, 0x01) or 0xD0 <= marker <= 0xD7:
                i += 2
                continue
            length = struct.unpack(">H", data[i + 2:i + 4])[0]
            if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                h, w = struct.unpack(">HH", data[i + 5:i + 9])
                return "image/jpeg", w, h
            i += 2 + length
        return None
    return None


EXT = {"image/png": "png", "image/jpeg": "jpg", "image/gif": "gif", "image/webp": "webp"}
REFERENCE_TYPES = ("image/png", "image/jpeg", "image/webp")


# --------------------------------------------------------------------------
# reference images
# --------------------------------------------------------------------------

def reference_list(value):
    """Take the shapes models actually send: an array, one string, or a JSON array inside a string."""
    if value is None:
        return []
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return []
        if text.startswith("["):
            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                fail(f"reference_images 不是合法的 JSON：{text[:200]}")
        else:
            return [text]
    if not isinstance(value, list):
        fail("reference_images 要是路径或网址的数组")
    out = []
    for item in value:
        if not isinstance(item, str):
            fail(f"reference_images 里的每一项要是字符串，这一项是 {json.dumps(item, ensure_ascii=False)[:100]}")
        if item.strip():
            out.append(item.strip())
    if value and not out:
        fail("reference_images 给了，但里面没有一个能用的路径或网址")
    return out


def load_reference(ref):
    """Return (bytes, mime) for one reference, or fail with why."""
    if ref.startswith(("http://", "https://")):
        try:
            data = download(ref, MAX_REFERENCE_BYTES, REFERENCE_TIMEOUT)
        except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
            fail(f"参考图下不下来：{ref}（{exc}）")
    else:
        path = os.path.expanduser(ref)
        try:
            with open(path, "rb") as fh:
                data = fh.read(MAX_REFERENCE_BYTES + 1)
        except OSError as exc:
            fail(f"参考图读不了：{ref}（{exc.strerror or exc}）")
        if len(data) > MAX_REFERENCE_BYTES:
            fail(f"参考图超过 {MAX_REFERENCE_BYTES >> 20} MiB：{ref}")
    info = sniff(data)
    if not info or info[0] not in REFERENCE_TYPES:
        fail(f"参考图要是 PNG、JPEG 或 WebP：{ref}")
    return data, info[0]


# --------------------------------------------------------------------------
# request
# --------------------------------------------------------------------------

def resolve_size(fixed, model, aspect):
    """OpenAI 官方和兼容接口：几档固定尺寸。"""
    if fixed:
        return fixed
    if is_gpt_image(model):
        if aspect == "1:1":
            return "1024x1024"
        return "1024x1536" if aspect in PORTRAIT else "1536x1024" if aspect in LANDSCAPE else "auto"
    return "1024x1792" if aspect in PORTRAIT else "1792x1024" if aspect in LANDSCAPE else "1024x1024"


def rightcode_size(fixed, aspect, resolution):
    """RightCode 的 OpenAI 系模型：按宽高比和清晰度算出合规的像素尺寸。"""
    if fixed:
        return fixed
    if aspect == "auto":
        return "auto"
    w_ratio, h_ratio = (int(part) for part in aspect.split(":"))
    pixels = RIGHTCODE_PIXELS[resolution]
    width = (pixels * w_ratio / h_ratio) ** 0.5
    height = width * h_ratio / w_ratio
    scale = min(1.0, RIGHTCODE_MAX_SIDE / max(width, height))
    width = int(width * scale) // 16 * 16
    height = min(RIGHTCODE_MAX_SIDE, round(width * h_ratio / w_ratio / 16) * 16)
    if width * height > RIGHTCODE_PIXELS["4K"]:
        height -= 16
    if width * height < RIGHTCODE_MIN_PIXELS:
        width, height = width + 16, height + 16
    return f"{width}x{height}"


def multipart(fields, files):
    boundary = f"----miyu{uuid.uuid4().hex}"
    out = bytearray()
    for name, value in fields.items():
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"{name}\"\r\n\r\n"
                f"{value}\r\n").encode()
    for index, (data, mime) in enumerate(files, 1):
        out += (f"--{boundary}\r\nContent-Disposition: form-data; name=\"image[]\"; "
                f"filename=\"reference-{index}.{EXT[mime]}\"\r\nContent-Type: {mime}\r\n\r\n").encode()
        out += data + b"\r\n"
    out += f"--{boundary}--\r\n".encode()
    return bytes(out), f"multipart/form-data; boundary={boundary}"


def headers_for(key, content_type=None):
    headers = {"Authorization": f"Bearer {key}", "User-Agent": "miyu-ai-draw/0.2"}
    if content_type:
        headers["Content-Type"] = content_type
    return headers


def common_fields(settings, model, quality_ok, format_ok, transparent_ok, notes):
    """画质、格式、背景：服务不认的值换掉或不传，并在 notes 里说一声。"""
    fields = {}
    quality = text_setting(settings, "quality", "auto")
    if quality in ("xhigh", "max") and not quality_ok:
        notes.append(f"画质 {quality} 只有 RightCode 的 gpt-image-2.5、2.6 认，这次按 high 画。")
        quality = "high"
    if quality != "auto":
        fields["quality"] = quality
    if not is_gpt_image(model):
        return fields
    output_format = text_setting(settings, "output_format", "png")
    if output_format == "gif" and not format_ok:
        notes.append("GIF 只有 RightCode 的 gpt-image-2.6 模型能画，这次画的是 PNG。")
        output_format = "png"
    if output_format != "png":
        fields["output_format"] = output_format
    background = text_setting(settings, "background", "auto")
    if background == "transparent" and not transparent_ok:
        notes.append("RightCode 不支持透明背景，这次没有传。")
        background = "auto"
    if background != "auto":
        fields["background"] = background
    return fields


def openai_fields(settings, model, prompt, aspect, notes):
    fields = {"model": model, "prompt": prompt, "n": 1}
    size = resolve_size(text_setting(settings, "size"), model, aspect)
    if size:
        fields["size"] = size
    fields.update(common_fields(settings, model, False, False, True, notes))
    return fields


def openai_request(settings, base_url, key, model, prompt, aspect, references, notes):
    """OpenAI 官方和兼容接口带参考图时走 edits（multipart）。没参考图的 generations 见 openai_generate。"""
    fields = openai_fields(settings, model, prompt, aspect, notes)
    body, content_type = multipart(fields, references)
    return endpoint(base_url, "images/edits"), body, headers_for(key, content_type)


def rightcode_request(settings, base_url, key, model, prompt, aspect, resolution, references, notes):
    """RightCode：统一异步。OpenAI 系走 /v1/images/*，Gemini 系走 /v1beta/models/{model}:generateContent。"""
    headers = headers_for(key, "application/json")
    root = site_root(base_url)
    if is_gemini(model):
        parts = [{"text": prompt}]
        parts += [{"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode()}}
                  for data, mime in references]
        image_config = {"imageSize": resolution}
        if aspect != "auto":
            image_config["aspectRatio"] = aspect
        fields = {"async": True, "contents": [{"role": "user", "parts": parts}],
                  "generationConfig": {"imageConfig": image_config}}
        url = f"{root}/v1beta/models/{urllib.parse.quote(model, safe='')}:generateContent"
        return url, json.dumps(fields, ensure_ascii=False).encode(), headers

    fields = {"model": model, "prompt": prompt, "n": 1, "async": True,
              "size": rightcode_size(text_setting(settings, "size"), aspect, resolution)}
    fields.update(common_fields(settings, model, rightcode_extended(model), rightcode_gif(model), False, notes))
    if fields.get("output_format") == "gif":
        for name in ("frame_count", "frame_duration_ms"):
            value = settings.get(f"rightcode.{name}")
            if isinstance(value, int) and not isinstance(value, bool):
                fields[name] = value
    if text_setting(settings, "moderation", "auto") != "auto":
        fields["moderation"] = text_setting(settings, "moderation")
    path = "images/generations"
    if references:
        # JSON 传图才能异步（multipart 会同步等）：data URL 数组
        fields["images"] = [f"data:{mime};base64,{base64.b64encode(data).decode()}" for data, mime in references]
        path = "images/edits"
    return f"{root}/v1/{path}", json.dumps(fields, ensure_ascii=False).encode(), headers


def error_text(body, key):
    text = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body)
    try:
        detail = json.loads(text).get("error")
        if isinstance(detail, dict):
            text = detail.get("message") or text
        elif isinstance(detail, str):
            text = detail
    except (json.JSONDecodeError, AttributeError):
        pass
    text = " ".join(text.split())
    if key:
        text = text.replace(key, "***")
    return text[:500] + ("…" if len(text) > 500 else "")


class HttpError(Exception):
    """接口回了 HTTP 错误：code 是状态码，detail 是脱敏并截断后的服务原文。

    call_api 抛它而不是直接 fail，是为了让 generations 能在被拒一种
    response_format 时换下一种再试；其余调用方按原样报错。
    """

    def __init__(self, code, detail):
        super().__init__(detail)
        self.code = code
        self.detail = detail


def call_api(url, body, headers, timeout, key):
    """POST when body is given, GET otherwise; returns the raw response.

    HTTP 错误抛 HttpError，其余网络错误照旧直接失败。
    """
    request = urllib.request.Request(url, data=body, headers=headers, method="POST" if body is not None else "GET")
    try:
        with DIRECT.open(request, timeout=timeout) as response:
            return read_capped(response, MAX_RESULT_BYTES * 2)
    except urllib.error.HTTPError as exc:
        try:
            detail = error_text(exc.read(MAX_ERROR_BYTES), key)
        except OSError:
            detail = ""
        raise HttpError(exc.code, detail or exc.reason)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        reason = getattr(exc, "reason", None) or exc
        if isinstance(reason, TimeoutError):
            fail(f"等了 {timeout} 秒还没画完。画质、尺寸调低些，或者在软件包页把超时调长")
        fail(f"连不上生图接口 {urllib.parse.urlsplit(url).netloc}：{reason}")


def parse_json(raw):
    try:
        response = json.loads(raw)
    except json.JSONDecodeError:
        fail(f"生图接口交回的不是 JSON：{' '.join(raw[:200].decode('utf-8', 'replace').split())}")
    if not isinstance(response, dict):
        fail(f"生图接口交回的不是 JSON 对象：{json.dumps(response, ensure_ascii=False)[:300]}")
    return response


def response_format_rejected(exc, fmt):
    """接口是不是以参数错误拒了 response_format 本身，而不是提示词、size 这类别的问题。"""
    if exc.code not in (400, 422):
        return False
    detail = exc.detail.lower()
    if "response_format" in detail:
        return True
    return bool(fmt) and re.search(rf"(?<![a-z0-9_]){re.escape(fmt)}(?![a-z0-9_])", detail) is not None


def openai_generate(settings, base_url, key, model, prompt, aspect, notes, deadline):
    """OpenAI 和兼容接口的 generations：response_format 逐个试。

    非 gpt-image 模型按 b64_json → url → 不传的顺序试：先要直接交图，省一次
    下载，也不受网址过期和主机信任限制；有些兼容站点只收其中一种（实测有
    站点回 400「仅支持 response_format=url」，也有站点什么都不收），就换下一种。
    只在接口以 400/422 明确拒了某个格式时才换，其余错误原样报错、不重试
    （参数没过不会扣费，但别的问题重试一遍可能扣两次）；最后一种再被拒就报
    最后一次的错。哪种成功的、和被拒的哪种，都在 notes 里说一声。
    extract_image 对 b64_json 和 url 两种回法都认得，url 走 download 的检查。
    """
    fields = openai_fields(settings, model, prompt, aspect, notes)
    if is_gpt_image(model):
        if text_setting(settings, "moderation", "auto") != "auto":
            fields["moderation"] = text_setting(settings, "moderation")
        formats = [None]
    else:
        formats = ["b64_json", "url", None]
    url = endpoint(base_url, "images/generations")
    headers = headers_for(key, "application/json")
    dropped = []
    for index, fmt in enumerate(formats):
        attempt = dict(fields)
        if fmt:
            attempt["response_format"] = fmt
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            fail("生图还没画完就到了超时。画质、尺寸调低些，或者在软件包页把超时调长")
        try:
            response = parse_json(call_api(url, json.dumps(attempt, ensure_ascii=False).encode(),
                                            headers, max(1, int(remaining)), key))
        except HttpError as exc:
            if index == len(formats) - 1 or not response_format_rejected(exc, fmt):
                fail(f"生图接口回了 {exc.code}：{exc.detail}")
            dropped.append(fmt or "不传")
            progress(f"{model} rejected response_format={fmt or 'omitted'} ({exc.code}), trying another format")
            continue
        if dropped:
            used = f"response_format={fmt}" if fmt else "不传 response_format"
            notes.append(f"这个接口不认 {'、'.join(dropped)}，已自动改用 {used}。")
        return response


def task_error(response, key):
    error = response.get("error")
    if isinstance(error, dict):
        error = error.get("message") or error.get("code")
    return error_text(str(error or response.get("message") or response.get("status")), key)


def finished(response):
    return "data" in response or "candidates" in response


def rightcode_wait(url, body, headers, deadline, key, root):
    """提交任务，轮询 /v1/tasks/{id} 到交回 data（OpenAI 系）或 candidates（Gemini 系）。"""
    timeout = max(1, min(SUBMIT_TIMEOUT, int(deadline - time.monotonic())))
    response = parse_json(call_api(url, body, headers, timeout, key))
    if finished(response):
        return response
    if str(response.get("status", "")).lower() in RIGHTCODE_FAILED or not response.get("task_id"):
        fail(f"RightCode 没接下这个任务：{task_error(response, key)}")
    task_id = str(response["task_id"])
    if not re.fullmatch(r"[A-Za-z0-9_-]+", task_id):
        fail(f"RightCode 交回的任务编号不对：{task_id[:100]}")
    poll_url = f"{root}/v1/tasks/{task_id}"
    poll_headers = {k: v for k, v in headers.items() if k != "Content-Type"}
    progress(f"queued as {task_id}")
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            fail(f"任务 {task_id} 还没画完就到了超时。画质、尺寸调低些，或者在软件包页把超时调长")
        time.sleep(min(POLL_INTERVAL, remaining))
        response = parse_json(call_api(poll_url, None, poll_headers,
                                       max(1, min(POLL_REQUEST_TIMEOUT, int(deadline - time.monotonic()))), key))
        if finished(response):
            return response
        status = str(response.get("status", "")).lower()
        if status in RIGHTCODE_FAILED:
            fail(f"RightCode 没画成（{status}）：{task_error(response, key)}")
        if isinstance(response.get("progress"), (int, float)):
            progress(f"{status or 'drawing'} {int(response['progress'])}%")


def fetch(url, base_host, timeout):
    progress("downloading the image")
    try:
        return download(url, MAX_RESULT_BYTES, timeout, trusted_host=base_host)
    except (urllib.error.URLError, http.client.HTTPException, OSError, ValueError) as exc:
        fail(f"图画好了，但下不下来：{exc}")


def extract_image(response, base_host, timeout):
    """Return (bytes, revised prompt) from an OpenAI-style data list or Gemini-style candidates."""
    if "candidates" in response:
        for candidate in response.get("candidates") or []:
            parts = ((candidate or {}).get("content") or {}).get("parts") or [] if isinstance(candidate, dict) else []
            for part in parts:
                if not isinstance(part, dict):
                    continue
                inline = part.get("inline_data") or part.get("inlineData")
                if isinstance(inline, dict) and isinstance(inline.get("data"), str):
                    try:
                        return base64.b64decode(inline["data"], validate=True), ""
                    except ValueError:
                        fail("生图接口交回的图片数据解不开")
                text = part.get("text")
                if isinstance(text, str) and text.strip().startswith(("http://", "https://")):
                    return fetch(text.strip(), base_host, timeout), ""
        fail(f"生图接口交回的里面没有图：{json.dumps(response, ensure_ascii=False)[:300]}")
    items = response.get("data")
    if not isinstance(items, list) or not items or not isinstance(items[0], dict):
        fail(f"生图接口交回的里面没有图：{json.dumps(response, ensure_ascii=False)[:300]}")
    first = items[0]
    revised = first.get("revised_prompt") if isinstance(first.get("revised_prompt"), str) else ""
    if isinstance(first.get("b64_json"), str):
        try:
            return base64.b64decode(first["b64_json"], validate=True), revised
        except ValueError:
            fail("生图接口交回的 b64_json 解不开")
    if isinstance(first.get("url"), str):
        return fetch(first["url"], base_host, timeout), revised
    fail("生图接口交回的里面既没有 b64_json 也没有 url")


# --------------------------------------------------------------------------

def slug(prompt):
    kept = "".join(ch if ch.isalnum() else "-" for ch in prompt.strip())
    kept = re.sub(r"-+", "-", kept).strip("-")
    return kept[:24] or "image"


def human(size):
    return f"{size / 1024:.0f} KiB" if size < 1 << 20 else f"{size / (1 << 20):.1f} MiB"


def prune(root, keep):
    """Keep only the newest `keep` images in the cache."""
    try:
        entries = [e for e in os.scandir(root) if e.is_file(follow_symlinks=False)]
    except OSError:
        return
    entries.sort(key=lambda e: e.stat(follow_symlinks=False).st_mtime, reverse=True)
    for entry in entries[keep:]:
        try:
            os.remove(entry.path)
        except OSError:
            pass


def main():
    try:
        args = json.load(sys.stdin)
    except json.JSONDecodeError as exc:
        fail(f"参数不是 JSON：{exc}")
    if not isinstance(args, dict):
        fail("参数要是一个 JSON 对象")
    settings = load_settings()
    provider, base_url, key, model = provider_config(settings)
    if not key:
        fail(f"还没填 API Key：在设置的「软件包」页找「AI 生图」，在 {PROVIDER_NAMES[provider]} 那一节填 API Key")
    if not base_url:
        fail(f"还没填接口地址：在设置的「软件包」页找「AI 生图」，在 {PROVIDER_NAMES[provider]} 那一节填接口地址")
    if not model:
        fail(f"还没填模型：在设置的「软件包」页找「AI 生图」，在 {PROVIDER_NAMES[provider]} 那一节填模型")

    prompt = str(args.get("prompt") or "").strip()
    if not prompt:
        fail("prompt 是空的：要画什么")
    aspect = str(args.get("aspect_ratio") or text_setting(settings, "aspect_ratio", "auto")).strip()
    if aspect not in ASPECTS:
        fail(f"aspect_ratio 只认 {'、'.join(ASPECTS)}")
    resolution = str(args.get("resolution") or text_setting(settings, "resolution", "1K")).strip().upper()
    if resolution not in RESOLUTIONS:
        fail(f"resolution 只认 {'、'.join(RESOLUTIONS)}")
    refs = reference_list(args.get("reference_images"))
    if len(refs) > MAX_REFERENCES:
        fail(f"参考图最多 {MAX_REFERENCES} 张，给了 {len(refs)} 张")
    references = [load_reference(ref) for ref in refs]

    timeout = settings.get("timeout")
    timeout = timeout if isinstance(timeout, int) and not isinstance(timeout, bool) and 30 <= timeout <= 600 else 300
    notes = []
    progress(f"drawing with {model} on {PROVIDER_NAMES[provider]}")
    started = time.monotonic()
    if provider == "rightcode":
        url, body, headers = rightcode_request(settings, base_url, key, model, prompt, aspect, resolution,
                                               references, notes)
        try:
            response = rightcode_wait(url, body, headers, started + timeout, key, site_root(base_url))
        except HttpError as exc:
            fail(f"生图接口回了 {exc.code}：{exc.detail}")
    elif references:
        url, body, headers = openai_request(settings, base_url, key, model, prompt, aspect, references, notes)
        try:
            response = parse_json(call_api(url, body, headers, timeout, key))
        except HttpError as exc:
            fail(f"生图接口回了 {exc.code}：{exc.detail}")
    else:
        url = endpoint(base_url, "images/generations")
        response = openai_generate(settings, base_url, key, model, prompt, aspect, notes, started + timeout)
    download_timeout = max(REFERENCE_TIMEOUT, int(started + timeout - time.monotonic()))
    data, revised = extract_image(response, (urllib.parse.urlsplit(url).hostname or "").lower(), download_timeout)
    elapsed = time.monotonic() - started
    info = sniff(data)
    if not info:
        fail("生图接口交回的不是认得的图片（PNG、JPEG、GIF、WebP）")
    mime, width, height = info

    # 本机会话给用户的图片目录，存了就是人的；群里这类会话没有，退回缓存、只留最近几张
    pictures = os.environ.get("MIYU_PICTURES_DIR")
    base = pictures or os.environ.get("MIYU_CACHE_DIR") or os.environ.get("MIYU_SCRIPT_CACHE_DIR")
    if not base:
        fail("没有图片目录也没有脚本缓存目录（MIYU_PICTURES_DIR、MIYU_CACHE_DIR），要在 Miyu 里调")
    folder = os.path.join(base, "AI生图" if pictures else "images")
    try:
        os.makedirs(folder, exist_ok=True)
    except OSError as exc:
        fail(f"建不了 {folder}：{exc}")
    stem = os.path.join(folder, f"{time.strftime('%Y%m%d-%H%M%S')}-{slug(prompt)}")
    path, number = f"{stem}.{EXT[mime]}", 1
    while os.path.lexists(path):
        number += 1
        path = f"{stem}-{number}.{EXT[mime]}"
    try:
        with open(path, "xb") as fh:
            fh.write(data)
    except OSError as exc:
        fail(f"图画好了，但存不进 {path}：{exc}")
    if not pictures:
        prune(folder, keep=KEEP_CACHED)

    attach_dir = os.environ.get("MIYU_IMAGES_DIR") or os.environ.get("MIYU_SCRIPT_IMAGES_DIR")
    attached = bool(attach_dir) and len(data) <= ATTACH_BYTES and max(width, height) <= ATTACH_SIDE
    if attached:
        shutil.copy(path, os.path.join(attach_dir, os.path.basename(path)))

    out = [f"画好了，存在 `{path}` — {width}×{height} {EXT[mime].upper()} {human(len(data))}，用了 {elapsed:.0f} 秒。"]
    if references:
        out.append(f"照 {len(references)} 张参考图画的。")
    out.extend(notes)
    if revised and revised != prompt:
        out.append(f"服务改写后的提示词：{revised}")
    if attached:
        out.append("图附在后面给你看。")
    else:
        out.append("没有附图给你看（图超过 5 MiB 或这里收不了图）。")
    if pictures:
        out.append("要给用户看，用 show 工具打开这个路径。图存在用户的图片目录里；用户不要的，删掉就行。")
    else:
        out.append(f"要给用户看，用 show 工具打开这个路径。图在缓存里，只留最近 {KEEP_CACHED} 张；用户要留的，拷到工作区或用户说的地方。")
    print("\n".join(out))


if __name__ == "__main__":
    main()
