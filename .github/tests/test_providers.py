# 供应商和 RightCode 异步接口的测试（0.2.0，照 https://docs.rightapi.ai/docs/rc_draw/）。
#
# 跑法（在仓库根）：
#   python3 -I -B -m unittest discover -s .github/tests
#
# 只用标准库；不联网：call_api、download 换成桩，按请求的网址交回构造的响应。

import base64
import importlib.util
import io
import json
import os
import pathlib
import struct
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

SCRIPT = pathlib.Path(__file__).resolve().parents[2] / "scripts" / "ai_draw.py"
PNG = b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR" + struct.pack(">II", 64, 48) + b"\x08\x06\x00\x00\x00"


def load():
    sys.dont_write_bytecode = True
    spec = importlib.util.spec_from_file_location("ai_draw_under_test", SCRIPT)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class RightCodeSize(unittest.TestCase):
    """文档的尺寸规则：宽高是 16 的倍数、不超过 3840，长短边不超过 3:1，总像素 655,360–8,294,400。"""

    def setUp(self):
        self.mod = load()

    def test_every_aspect_and_resolution_is_legal(self):
        for aspect in self.mod.ASPECTS:
            if aspect == "auto":
                continue
            for resolution in self.mod.RESOLUTIONS:
                size = self.mod.rightcode_size("", aspect, resolution)
                w, h = (int(x) for x in size.split("x"))
                where = f"{aspect} {resolution} → {size}"
                self.assertEqual((w % 16, h % 16), (0, 0), where)
                self.assertLessEqual(max(w, h), 3840, where)
                self.assertLessEqual(max(w, h) / min(w, h), 3, where)
                self.assertGreaterEqual(w * h, 655_360, where)
                self.assertLessEqual(w * h, 8_294_400, where)
                aw, ah = (int(x) for x in aspect.split(":"))
                self.assertAlmostEqual(w / h, aw / ah, delta=0.03, msg=where)

    def test_known_values(self):
        self.assertEqual(self.mod.rightcode_size("", "16:9", "4K"), "3840x2160")
        self.assertEqual(self.mod.rightcode_size("", "1:1", "1K"), "1024x1024")
        self.assertEqual(self.mod.rightcode_size("", "1:1", "2K"), "2048x2048")

    def test_auto_and_fixed(self):
        self.assertEqual(self.mod.rightcode_size("", "auto", "2K"), "auto")
        self.assertEqual(self.mod.rightcode_size("1536x1024", "1:1", "4K"), "1536x1024")


class Sandbox(unittest.TestCase):
    """临时目录当图片目录；接口换成桩：按网址查 self.responses。"""

    settings = {}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = pathlib.Path(self.tmp.name)
        (root / "pictures").mkdir()
        env = {k: v for k, v in os.environ.items() if not k.startswith(("MIYU_", "XDG_"))}
        env.update(HOME=str(root / "home"), MIYU_PICTURES_DIR=str(root / "pictures"),
                   MIYU_SETTINGS_JSON=json.dumps(self.settings))
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)
        self.root = root
        self.mod = load()
        self.mod.POLL_INTERVAL = 0
        self.requests = []
        self.responses = {}
        self.downloads = []
        self.timeouts = []

        def fake_call_api(url, body, headers, timeout, key):
            self.requests.append((url, json.loads(body) if body and headers.get("Content-Type") == "application/json"
                                  else body, headers))
            self.timeouts.append(timeout)
            queue = self.responses[url]
            item = queue.pop(0) if len(queue) > 1 else queue[0]
            if isinstance(item, Exception):
                raise item
            return json.dumps(item).encode()

        def fake_download(url, limit, timeout, trusted_host=""):
            self.downloads.append(url)
            return PNG

        self.mod.call_api = fake_call_api
        self.mod.download = fake_download

    def call(self, args):
        out = io.StringIO()
        code = 0
        with mock.patch.object(sys, "stdin", io.StringIO(json.dumps(args))), redirect_stdout(out), \
                mock.patch.object(sys, "stderr", io.StringIO()):
            try:
                self.mod.main()
            except SystemExit as exc:
                code = exc.code or 0
        return code, out.getvalue()

    def reference(self):
        path = self.root / "ref.png"
        path.write_bytes(PNG)
        return str(path)


SUBMITTED = {"task_id": "task_abc123", "status": "processing", "progress": 0}
RUNNING = {"task_id": "task_abc123", "status": "in_progress", "progress": 45}


class RightCodeOpenAI(Sandbox):
    settings = {"provider": "rightcode", "rightcode.api_key": "sk-rc", "rightcode.model": "gpt-image-2.5-flare",
                "quality": "xhigh", "background": "transparent", "aspect_ratio": "16:9", "resolution": "2K"}

    def test_submit_then_poll(self):
        self.responses = {
            "https://api.site/v1/images/generations": [SUBMITTED],
            "https://api.site/v1/tasks/task_abc123": [RUNNING, {"created": 1, "data": [{"url": "https://cdn.x/a.png"}]}],
        }
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)
        url, body, headers = self.requests[0]
        self.assertTrue(body["async"])
        self.assertEqual(body["model"], "gpt-image-2.5-flare")
        self.assertEqual(body["quality"], "xhigh")
        self.assertEqual(body["size"], "2720x1536")
        self.assertNotIn("background", body)
        self.assertNotIn("aspect_ratio", body)
        self.assertEqual(headers["Authorization"], "Bearer sk-rc")
        self.assertEqual([r[0] for r in self.requests[1:]], ["https://api.site/v1/tasks/task_abc123"] * 2)
        self.assertIsNone(self.requests[1][1])
        self.assertEqual(self.downloads, ["https://cdn.x/a.png"])
        self.assertIn("不支持透明背景", out)
        self.assertEqual(len(list((self.root / "pictures" / "AI生图").glob("*.png"))), 1)

    def test_references_go_to_edits_as_data_urls(self):
        self.responses = {
            "https://api.site/v1/images/edits": [SUBMITTED],
            "https://api.site/v1/tasks/task_abc123": [{"data": [{"url": "https://cdn.x/a.png"}]}],
        }
        code, out = self.call({"prompt": "换背景", "reference_images": [self.reference()]})
        self.assertEqual(code, 0, out)
        body = self.requests[0][1]
        self.assertTrue(body["async"])
        self.assertEqual(len(body["images"]), 1)
        self.assertTrue(body["images"][0].startswith("data:image/png;base64,"))

    def test_task_failure_reports_message(self):
        self.responses = {
            "https://api.site/v1/images/generations": [SUBMITTED],
            "https://api.site/v1/tasks/task_abc123": [
                {"status": "failed", "progress": 100, "error": {"message": "上游生成失败", "code": ""}}],
        }
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertIn("上游生成失败", out)

    def test_submit_failure_reports_string_error(self):
        self.responses = {"https://api.site/v1/images/generations": [
            {"task_id": "task_abc123", "status": "failed", "error": "上游 HTTP 404: sk-rc not found"}]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertIn("上游 HTTP 404", out)
        self.assertNotIn("sk-rc", out)

    def test_poll_times_out(self):
        self.responses = {
            "https://api.site/v1/images/generations": [SUBMITTED],
            "https://api.site/v1/tasks/task_abc123": [RUNNING],
        }
        clock = iter(range(0, 10_000, 100))
        with mock.patch.object(self.mod.time, "monotonic", lambda: next(clock)), \
                mock.patch.object(self.mod.time, "sleep", lambda s: None):
            code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertIn("超时", out)


class RightCodeAddressWithVersion(Sandbox):
    settings = {"provider": "rightcode", "rightcode.api_key": "sk-rc", "rightcode.base_url": "https://api.site/v1/"}

    def test_version_segment_is_not_doubled(self):
        self.responses = {
            "https://api.site/v1/images/generations": [SUBMITTED],
            "https://api.site/v1/tasks/task_abc123": [{"data": [{"url": "https://cdn.x/a.png"}]}],
        }
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)


class RightCodeGemini(Sandbox):
    settings = {"provider": "rightcode", "rightcode.api_key": "sk-rc",
                "rightcode.model": "gemini-3-pro-image-preview", "resolution": "2K", "quality": "high"}

    def test_generate_content_with_reference(self):
        url = "https://api.site/v1beta/models/gemini-3-pro-image-preview:generateContent"
        self.responses = {
            url: [SUBMITTED],
            "https://api.site/v1/tasks/task_abc123": [{"candidates": [{"content": {"role": "model", "parts": [
                {"text": "https://cdn.x/g.png"}]}, "finishReason": "STOP", "index": 0}]}],
        }
        code, out = self.call({"prompt": "杂志封面", "aspect_ratio": "4:3", "reference_images": [self.reference()]})
        self.assertEqual(code, 0, out)
        body = self.requests[0][1]
        self.assertTrue(body["async"])
        parts = body["contents"][0]["parts"]
        self.assertEqual(parts[0], {"text": "杂志封面"})
        self.assertEqual(parts[1]["inline_data"]["mime_type"], "image/png")
        self.assertEqual(base64.b64decode(parts[1]["inline_data"]["data"]), PNG)
        self.assertEqual(body["generationConfig"]["imageConfig"], {"imageSize": "2K", "aspectRatio": "4:3"})
        self.assertNotIn("quality", json.dumps(body))
        self.assertEqual(self.downloads, ["https://cdn.x/g.png"])

    def test_auto_aspect_is_not_sent(self):
        url = "https://api.site/v1beta/models/gemini-3-pro-image-preview:generateContent"
        self.responses = {url: [{"candidates": [{"content": {"parts": [
            {"inlineData": {"mimeType": "image/png", "data": base64.b64encode(PNG).decode()}}]}}]}]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.requests[0][1]["generationConfig"]["imageConfig"], {"imageSize": "2K"})
        self.assertEqual(self.downloads, [])


class RightCodeGif(Sandbox):
    settings = {"provider": "rightcode", "rightcode.api_key": "sk-rc", "rightcode.model": "gpt-image-2.6-flare",
                "output_format": "gif", "rightcode.frame_count": 12, "rightcode.frame_duration_ms": 100}

    def test_gif_fields(self):
        self.responses = {"https://api.site/v1/images/generations": [{"data": [{"url": "https://cdn.x/a.png"}]}]}
        code, out = self.call({"prompt": "挥手的猫"})
        self.assertEqual(code, 0, out)
        body = self.requests[0][1]
        self.assertEqual((body["output_format"], body["frame_count"], body["frame_duration_ms"]), ("gif", 12, 100))


class OpenAIOfficial(Sandbox):
    settings = {"provider": "openai", "openai.api_key": "sk-oa", "quality": "max", "output_format": "gif",
                "rightcode.api_key": "sk-rc"}

    def test_fixed_address_and_downgrades(self):
        self.responses = {"https://api.openai.com/v1/images/generations": [
            {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)
        url, body, headers = self.requests[0]
        self.assertEqual(headers["Authorization"], "Bearer sk-oa")
        self.assertNotIn("async", body)
        self.assertEqual(body["quality"], "high")
        self.assertNotIn("output_format", body)
        self.assertIn("按 high 画", out)
        self.assertIn("画的是 PNG", out)

    def test_references_use_multipart_edits(self):
        self.responses = {"https://api.openai.com/v1/images/edits": [
            {"data": [{"b64_json": base64.b64encode(PNG).decode()}]}]}
        code, out = self.call({"prompt": "猫", "reference_images": [self.reference()]})
        self.assertEqual(code, 0, out)
        self.assertTrue(self.requests[0][2]["Content-Type"].startswith("multipart/form-data"))

    def test_gpt_image_omits_response_format(self):
        self.responses = {"https://api.openai.com/v1/images/generations": [
            self.mod.HttpError(400, "invalid response_format")]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertEqual(len(self.requests), 1)
        self.assertNotIn("response_format", self.requests[0][1])
        self.assertIn("invalid response_format", out)


class CompatibleResponseFormatFallback(Sandbox):
    settings = {"provider": "compatible", "compatible.base_url": "https://compat.example/v1",
                "compatible.api_key": "sk-c", "compatible.model": "dall-e-3"}
    URL = "https://compat.example/v1/images/generations"

    def test_b64_json_accepted_on_first_try(self):
        self.responses = {self.URL: [{"data": [{"b64_json": base64.b64encode(PNG).decode()}]}]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)
        self.assertEqual(len(self.requests), 1)
        self.assertEqual(self.requests[0][1]["response_format"], "b64_json")
        self.assertNotIn("自动改用", out)

    def test_fallback_from_b64_json_to_url(self):
        self.responses = {self.URL: [
            self.mod.HttpError(400, "站点用户 API 目前仅支持 response_format=url"),
            {"data": [{"url": "https://cdn.example/out.png"}]},
        ]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)
        self.assertEqual([r[1].get("response_format") for r in self.requests], ["b64_json", "url"])
        self.assertEqual(self.downloads, ["https://cdn.example/out.png"])
        self.assertIn("这个接口不认 b64_json，已自动改用 response_format=url。", out)

    def test_fallback_to_omitted_response_format(self):
        self.responses = {self.URL: [
            self.mod.HttpError(400, "unsupported b64_json"),
            self.mod.HttpError(422, "不支持url参数"),
            {"data": [{"b64_json": base64.b64encode(PNG).decode()}]},
        ]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)
        self.assertEqual([r[1].get("response_format") for r in self.requests], ["b64_json", "url", None])
        self.assertNotIn("response_format", self.requests[2][1])
        self.assertIn("这个接口不认 b64_json、url，已自动改用 不传 response_format。", out)

    def test_unrelated_400_does_not_retry(self):
        self.responses = {self.URL: [self.mod.HttpError(400, "content policy violation")]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertEqual(len(self.requests), 1)
        self.assertIn("content policy violation", out)

    def test_url_substring_does_not_trigger_false_retry(self):
        self.responses = {self.URL: [
            self.mod.HttpError(400, "unsupported response_format"),
            self.mod.HttpError(400, "invalid image_url in prompt"),
        ]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertEqual([r[1].get("response_format") for r in self.requests], ["b64_json", "url"])
        self.assertIn("invalid image_url in prompt", out)

    def test_all_formats_rejected_reports_last_error(self):
        self.responses = {self.URL: [
            self.mod.HttpError(422, "invalid response_format: b64_json"),
            self.mod.HttpError(422, "invalid response_format: url"),
            self.mod.HttpError(422, "missing response_format"),
        ]}
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertEqual(len(self.requests), 3)
        self.assertIn("missing response_format", out)

    def test_retry_deducts_elapsed_timeout(self):
        self.responses = {self.URL: [
            self.mod.HttpError(400, "only response_format=url supported"),
            {"data": [{"url": "https://cdn.example/out.png"}]},
        ]}
        clock = iter([100.0, 100.0, 125.0, 130.0, 131.0])
        with mock.patch.object(self.mod.time, "monotonic", lambda: next(clock)):
            code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 0, out)
        self.assertEqual(self.timeouts, [300, 275])


class MissingConfig(Sandbox):
    settings = {"provider": "compatible", "compatible.api_key": "sk-x"}

    def test_compatible_needs_address(self):
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertIn("接口地址", out)


class MissingKey(Sandbox):
    settings = {"provider": "rightcode", "openai.api_key": "sk-oa"}

    def test_key_of_chosen_provider(self):
        code, out = self.call({"prompt": "猫"})
        self.assertEqual(code, 1)
        self.assertIn("RightCode", out)
        self.assertIn("API Key", out)


if __name__ == "__main__":
    unittest.main()
