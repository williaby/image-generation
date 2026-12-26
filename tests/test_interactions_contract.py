"""Contract tests: the real google-genai SDK against a local HTTP server.

Every other test replaces the SDK client, so none of them can notice that the
SDK sends something other than what the CLI intended. These tests keep the real
SDK in the loop and check what goes over the wire: the endpoint, the API
version, the body, and above all how many requests one failure costs.
"""

from __future__ import annotations

import base64
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import TYPE_CHECKING, Any

import pytest

if TYPE_CHECKING:
    from collections.abc import Iterator
    from pathlib import Path

_PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 8


class _FakeApi:
    """A local stand-in for generativelanguage.googleapis.com."""

    def __init__(self) -> None:
        self.status = 200
        self.delay = 0.0
        self.body: dict[str, Any] = {
            "id": "v1_abc",
            "status": "completed",
            "steps": [
                {
                    "type": "model_output",
                    "content": [
                        {
                            "type": "image",
                            "mime_type": "image/png",
                            "data": base64.standard_b64encode(_PNG).decode("ascii"),
                        }
                    ],
                }
            ],
        }
        # Answers for the first requests, as (status, body); then the ones above.
        self.script: list[tuple[int, dict[str, Any]]] = []
        self.requests: list[tuple[str, dict[str, str], dict[str, Any]]] = []
        api = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                raw = self.rfile.read(int(self.headers["Content-Length"]))
                headers = {k.lower(): v for k, v in self.headers.items()}
                api.requests.append((self.path, headers, json.loads(raw)))
                time.sleep(api.delay)
                status, body = (
                    api.script.pop(0) if api.script else (api.status, api.body)
                )
                payload = json.dumps(body).encode()
                try:
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                except (BrokenPipeError, ConnectionResetError):
                    return  # the client gave up first, as the timeout test intends

            def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"


@pytest.fixture
def api(
    block_gemini_network: None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[_FakeApi]:
    from scripts import generate_image as mod

    fake = _FakeApi()
    thread = threading.Thread(target=fake.server.serve_forever, daemon=True)
    thread.start()
    monkeypatch.setenv("GOOGLE_GEMINI_BASE_URL", fake.url)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    monkeypatch.setenv("GEMINI_API_KEY", "contract-key")
    monkeypatch.setattr(mod, "__file__", str(tmp_path / "scripts/generate_image.py"))
    yield fake
    fake.server.shutdown()
    fake.server.server_close()
    thread.join()


def _generate(**kwargs: Any) -> Any:
    from scripts import generate_image as mod

    return mod.generate_images(prompt="a cat", document_prompt=False, **kwargs)


class TestWireFormat:
    def test_endpoint_key_and_body(self, api: _FakeApi) -> None:
        paths = _generate(aspect_ratio="8:1", image_size="8K", thinking_level="high")

        assert [path.read_bytes() for path in paths] == [_PNG]
        [(path, headers, body)] = api.requests
        assert path == "/v1beta/interactions"
        assert headers["x-goog-api-key"] == "contract-key"
        assert "contract-key" not in json.dumps(body)
        assert body["model"] == "gemini-nano-banana-3"
        assert body["store"] is False
        assert body["generation_config"] == {"thinking_level": "high"}
        assert body["response_format"] == {
            "type": "image",
            "aspect_ratio": "8:1",
            "image_size": "8K",
            "mime_type": "image/png",
        }
        assert "a cat" in json.dumps(body["input"])

    def test_mask_annotations_survive_the_sdk(self, api: _FakeApi) -> None:
        from scripts import _gemini
        from scripts import generate_image as mod
        from scripts._config import MODELS

        blocks = [
            _gemini.image_block(_PNG, "image/png", role)
            for role in ("base_image", "mask")
        ]
        request = _gemini.build_generation_request(
            MODELS["nb3"], "edit", blocks, _gemini.GenerationOptions(mask=True)
        )
        mod._call_gemini("contract-key", request)

        wire = json.dumps(api.requests[0][2]["input"])
        assert '"reference_type": "base_image"' in wire
        assert '"reference_type": "mask"' in wire

    def test_upscale_task_survives_the_sdk(self, api: _FakeApi) -> None:
        from scripts import _gemini
        from scripts import generate_image as mod
        from scripts._config import MODELS

        block = _gemini.image_block(_PNG, "image/png")
        mod._call_gemini(
            "contract-key",
            _gemini.build_upscale_request(MODELS["nb3"], [block], "4K", "png"),
        )

        body = api.requests[0][2]
        assert body["generation_config"] == {"image_config": {"task": "upscale"}}
        assert '"text"' not in json.dumps(body["input"])


class TestFailuresAreNotRetried:
    """A retried request can be billed twice, so each failure sends exactly one."""

    def test_timeout_is_as_long_as_google_asks_for(self) -> None:
        """Giving up early abandons a request that is still billed."""
        from scripts import generate_image as mod

        assert mod._GEMINI_TIMEOUT_MS >= 300_000

    @pytest.mark.parametrize("status", [403, 429, 500, 503])
    def test_server_error(self, api: _FakeApi, status: int) -> None:
        from scripts._config import GeminiAPIError

        api.status = status
        api.body = {"error": {"code": status, "message": "try later"}}

        with pytest.raises(GeminiAPIError, match="try later") as exc_info:
            _generate()

        assert len(api.requests) == 1
        assert ("no free tier" in str(exc_info.value)) is (status in (403, 429))

    def test_client_timeout(
        self, api: _FakeApi, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from scripts import generate_image as mod
        from scripts._config import GeminiAPIError

        monkeypatch.setattr(mod, "_GEMINI_TIMEOUT_MS", 200)
        api.delay = 0.6

        with pytest.raises(GeminiAPIError):
            _generate()
        time.sleep(1.0)

        assert len(api.requests) == 1

    def test_invalid_key_hint(self, api: _FakeApi) -> None:
        from scripts._config import GeminiAPIError

        api.status = 400
        api.body = {"error": {"code": 400, "message": "API key not valid."}}

        with pytest.raises(GeminiAPIError, match="Check that your GEMINI_API_KEY"):
            _generate()


class TestContinuation:
    """The SDK may split one long response over several requests."""

    def _first_half(self, api: _FakeApi) -> dict[str, Any]:
        return {
            **api.body,
            "status": "requires_continuation",
            "continuation_token": "t1",
        }

    def test_long_response_is_followed_to_the_end(self, api: _FakeApi) -> None:
        api.script = [(200, self._first_half(api))]

        assert len(_generate()) == 2
        # A cursor into the response, not a secret.
        assert api.requests[1][2]["continuation_token"] == "t1"  # noqa: S105
        assert api.requests[1][2]["store"] is False

    def test_images_already_paid_for_survive_a_later_failure(
        self, api: _FakeApi, tmp_path: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """Saved, but the run still fails: there may have been more images."""
        from scripts._config import GeminiAPIError

        api.script = [(200, self._first_half(api))]
        api.status = 503
        api.body = {"error": {"code": 503, "message": "try later"}}

        with pytest.raises(GeminiAPIError, match="cut short"):
            _generate()

        [path] = (tmp_path / "output").glob("*.png")
        assert path.read_bytes() == _PNG
        assert "try later" in capsys.readouterr().err
