import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

PROJECT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT))

from race_proxy_core import Backend, build_backends_from_models_file, race
from providers.base import Provider, probe_model
from repairs import RepairRegistry


class ProbeProvider(Provider):
    base_url = "https://example.invalid/v1"


NVIDIA_BASE_URL = "https://integrate.api.nvidia.com/v1"
NVIDIA_MODELS_FILE = PROJECT / "config" / "race-models.yaml"
EXPECTED_NVIDIA_MODELS = {
    "deepseek-ai/deepseek-v4.1-flash",
    "z-ai/glm-5.3-flash",
    "nvidia/nemotron-3-super-120b-a12b",
}


class FakeClock:
    def __init__(self):
        self.now = 1000.0

    def monotonic(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


class FakeCaller:
    def __init__(self, status, response=None):
        self.status = status
        self.response = response or b"{}"
        self.calls = 0
        self.payloads = []

    def call(self, payload_bytes, headers, timeout):
        self.calls += 1
        self.payloads.append(json.loads(payload_bytes))
        return self.status, self.response


class NvidiaCooldownTests(unittest.TestCase):
    def assert_cooldown_for_15_minutes(self, status):
        clock = FakeClock()
        caller = FakeCaller(status)
        backend = Backend(
            name=f"nvidia-{status}",
            base_url=NVIDIA_BASE_URL,
            model="deepseek-ai/deepseek-v4.1-flash",
            api_key=f"test-key-{status}",
            caller=caller,
            repairs=RepairRegistry(),
        )
        payload = {"messages": [{"role": "user", "content": "ping"}]}

        with patch("race_proxy_core.time.monotonic", clock.monotonic):
            first = backend.call(payload, timeout=1)
            self.assertEqual(status, first["status_code"])
            self.assertEqual(1, caller.calls)

            # Still disabled one second before the exact 15-minute expiry.
            clock.advance(899)
            race([backend], payload, timeout=1, require_finish_reason="stop")
            self.assertEqual(1, caller.calls)

            # At 15 minutes it is eligible again and receives a fresh attempt.
            clock.advance(1)
            race([backend], payload, timeout=1, require_finish_reason="stop")
            self.assertEqual(2, caller.calls)

    def test_401_disables_only_that_backend_for_15_minutes(self):
        self.assert_cooldown_for_15_minutes(401)

    def test_503_disables_only_that_backend_for_15_minutes(self):
        self.assert_cooldown_for_15_minutes(503)

    def test_cooling_nvidia_does_not_block_other_backends(self):
        failing_caller = FakeCaller(503)
        nvidia = Backend(
            name="nvidia-deepseek-v4.1-flash",
            base_url=NVIDIA_BASE_URL,
            model="deepseek-ai/deepseek-v4.1-flash",
            api_key="shared-nvidia-key",
            caller=failing_caller,
            repairs=RepairRegistry(),
        )
        payload = {"messages": [{"role": "user", "content": "ping"}]}
        nvidia.call(payload, timeout=1)

        success_body = json.dumps({
            "choices": [{
                "message": {"role": "assistant", "content": "pong"},
                "finish_reason": "stop",
            }]
        }).encode()
        sibling_caller = FakeCaller(503)
        nvidia_sibling = Backend(
            name="nvidia-glm-5.3-flash",
            base_url=NVIDIA_BASE_URL,
            model="z-ai/glm-5.3-flash",
            api_key="shared-nvidia-key",
            caller=sibling_caller,
            repairs=RepairRegistry(),
        )
        other_caller = FakeCaller(200, success_body)
        other = Backend(
            name="other-provider",
            base_url="https://example.invalid/v1",
            model="other-model",
            caller=other_caller,
            repairs=RepairRegistry(),
        )

        winner = race([nvidia, nvidia_sibling, other], payload, timeout=1, require_finish_reason="stop")

        self.assertTrue(winner["ok"])
        self.assertEqual("other-provider", winner["backend"])
        self.assertEqual(1, failing_caller.calls)
        self.assertEqual(0, sibling_caller.calls)
        self.assertEqual(1, other_caller.calls)

    def test_other_http_errors_do_not_trigger_the_401_503_cooldown(self):
        caller = FakeCaller(500)
        backend = Backend(
            name="nvidia-500",
            base_url=NVIDIA_BASE_URL,
            model="deepseek-ai/deepseek-v4.1-flash",
            api_key="test-key",
            caller=caller,
            repairs=RepairRegistry(),
        )
        payload = {"messages": [{"role": "user", "content": "ping"}]}
        backend.call(payload, timeout=1)
        race([backend], payload, timeout=1, require_finish_reason="stop")
        self.assertEqual(2, caller.calls)

    def test_nvidia_models_resolve_from_the_nvidia_credential_pool(self):
        with tempfile.TemporaryDirectory() as directory:
            pool_file = Path(directory) / "auth.json"
            pool_file.write_text(json.dumps({
                "credential_pool": {
                    "nvidia": [{
                        "id": "test-entry",
                        "priority": 1,
                        "access_token": "test-nvidia-key",
                    }]
                }
            }))
            backends = build_backends_from_models_file(
                str(NVIDIA_MODELS_FILE), "toolchain_mcp", pool_file=str(pool_file),
            )

        nvidia = [b for b in backends if b["base_url"] == NVIDIA_BASE_URL]
        self.assertEqual(EXPECTED_NVIDIA_MODELS, {b["model"] for b in nvidia})
        self.assertTrue(all(b["api_key"] == "test-nvidia-key" for b in nvidia))

    def test_nvidia_models_are_skipped_without_a_credential(self):
        with tempfile.TemporaryDirectory() as directory:
            pool_file = Path(directory) / "auth.json"
            pool_file.write_text(json.dumps({"credential_pool": {}}))
            backends = build_backends_from_models_file(
                str(NVIDIA_MODELS_FILE), "toolchain_mcp", pool_file=str(pool_file),
            )

        self.assertNotIn(NVIDIA_BASE_URL, {backend["base_url"] for backend in backends})

    def test_nvidia_models_fall_back_to_nvidia_api_key_environment_variable(self):
        with tempfile.TemporaryDirectory() as directory:
            pool_file = Path(directory) / "auth.json"
            pool_file.write_text(json.dumps({"credential_pool": {}}))
            with patch.dict(os.environ, {"NVIDIA_API_KEY": "environment-nvidia-key"}):
                backends = build_backends_from_models_file(
                    str(NVIDIA_MODELS_FILE), "toolchain_mcp", pool_file=str(pool_file),
                )

        nvidia = [backend for backend in backends if backend["base_url"] == NVIDIA_BASE_URL]
        self.assertEqual(EXPECTED_NVIDIA_MODELS, {backend["model"] for backend in nvidia})
        self.assertTrue(all(backend["api_key"] == "environment-nvidia-key" for backend in nvidia))

    def test_discovery_ping_sends_a_single_user_probe(self):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"{}"
        with patch("providers.base.urllib.request.urlopen", return_value=response) as urlopen:
            result = probe_model(ProbeProvider(), "nvidia/nemotron-3-super-120b-a12b")

        self.assertTrue(result["ok"])
        request = urlopen.call_args.args[0]
        body = json.loads(request.data)
        self.assertEqual("Reply with the single word OK", body["messages"][0]["content"])

    def test_multimodal_data_url_is_forwarded_unchanged_to_nvidia(self):
        response = json.dumps({
            "choices": [{
                "message": {"role": "assistant", "content": "A path through hills."},
                "finish_reason": "stop",
            }]
        }).encode()
        caller = FakeCaller(200, response)
        backend = Backend(
            name="nvidia-deepseek-v4.1-flash",
            base_url=NVIDIA_BASE_URL,
            model="deepseek-ai/deepseek-v4.1-flash",
            api_key="test-key",
            caller=caller,
            repairs=RepairRegistry(),
        )
        image_url = "data:image/jpeg;base64,QUJDRA=="
        payload = {
            "messages": [{"role": "user", "content": [
                {"type": "text", "text": "Describe this image."},
                {"type": "image_url", "image_url": {"url": image_url}},
            ]}],
            "max_tokens": 128,
            "stream": True,
        }

        result = backend.call(payload, timeout=1)

        self.assertTrue(result["ok"])
        sent = caller.payloads[0]
        self.assertEqual("deepseek-ai/deepseek-v4.1-flash", sent["model"])
        self.assertFalse(sent["stream"])
        self.assertEqual(image_url, sent["messages"][0]["content"][1]["image_url"]["url"])


if __name__ == "__main__":
    unittest.main()
