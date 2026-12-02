"""llama.cpp (llama-server) as a third model provider next to Ollama and LM Studio
(ask/app/llm.py LlamaCpp), with the stand-in server scripts/fake_llamacpp.py; no llama.cpp needed.
Run from the ask/ folder:  python -m unittest discover -s tests -v
"""
from __future__ import annotations

import os
import sys
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE / "scripts"))

from app import llm, perf              # noqa: E402
from app.ollama import OllamaError     # noqa: E402

try:                                   # scripts/ is not copied into the image
    import fake_llamacpp               # noqa: E402
    import fake_lmstudio               # noqa: E402
except ImportError:
    fake_llamacpp = None

CHAT = "llamacpp:gemma-4-31b-it-Q4_K_M.gguf"
EMBED = "llamacpp:nomic-embed-text-v1.5.Q8_0.gguf"


@unittest.skipIf(fake_llamacpp is None, "scripts/fake_llamacpp.py not found")
class LlamaCppTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.srv = ThreadingHTTPServer(("127.0.0.1", 0), fake_llamacpp.H)
        cls.url = f"http://127.0.0.1:{cls.srv.server_address[1]}"
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def setUp(self):
        p = mock.patch.object(llm, "in_container", return_value=False)
        p.start()
        self.addCleanup(p.stop)
        fake_llamacpp.API_KEY = ""
        self.cfg = {"ollama_url": "http://127.0.0.1:9", "ollama_enabled": False, "lmstudio_enabled": False,
                    "llamacpp_enabled": True, "llamacpp_url": self.url}

    def test_names_and_providers(self):
        self.assertEqual(llm.provider_of(CHAT), llm.LLAMACPP)
        self.assertEqual(llm.bare(CHAT), "gemma-4-31b-it-Q4_K_M.gguf")
        self.assertEqual(llm.provider_of("lmstudio:x"), llm.LMSTUDIO)
        self.assertEqual(llm.provider_of("qwen3:8b"), llm.OLLAMA)

    def test_models_listed_with_meta(self):
        res = llm.client(self.cfg).models()
        self.assertTrue(res["ok"])
        m = {x["name"]: x for x in res["models"]}
        self.assertEqual(m[CHAT]["kind"], "chat")
        self.assertIn("tools", m[CHAT]["capabilities"])
        self.assertEqual(m[CHAT]["parameter_size"], "30.7B")
        self.assertEqual(m[CHAT]["context"], 32768)                 # from /props, not n_ctx_train
        self.assertEqual(m[EMBED]["kind"], "embedding")
        self.assertTrue(res["providers"]["llamacpp"]["on"])

    def test_stream_embed_and_no_ttl(self):
        c = llm.client(self.cfg)
        out = list(c.chat_stream(CHAT, [{"role": "user", "content": "hi"}], options={"temperature": 0.2}, keep_alive="10m"))
        text = "".join((o.get("message") or {}).get("content") or "" for o in out)
        self.assertIn("stand-in answer", text)
        self.assertEqual(out[-1]["eval_count"], 42)
        self.assertEqual(fake_lmstudio.LAST["model"], "gemma-4-31b-it-Q4_K_M.gguf")
        self.assertNotIn("ttl", fake_lmstudio.LAST)                # LM Studio only
        a, = c.embed(EMBED, ["vm cpu ready"])
        self.assertEqual(a, fake_lmstudio.embed("vm cpu ready"))

    def test_tools(self):
        tools = [{"type": "function", "function": {"name": "Get-HostUptime", "description": "d",
                                                    "parameters": {"type": "object", "properties": {"host": {"type": "string"}}}}}]
        out = list(llm.client(self.cfg).chat_stream(CHAT, [{"role": "user", "content": "host uptime?"}], options={}, tools=tools))
        self.assertEqual(out[-1]["message"]["tool_calls"][0]["function"]["name"], "Get-HostUptime")

    def test_off_and_unreachable(self):
        with self.assertRaises(OllamaError) as e:
            llm.client({**self.cfg, "llamacpp_enabled": False, "ollama_enabled": True}).embed(EMBED, ["a"])
        self.assertIn("llama.cpp is turned off", str(e.exception))
        bad = llm.check(llm.LLAMACPP, "http://127.0.0.1:9")
        self.assertFalse(bad["ok"])
        self.assertIn("Cannot reach llama.cpp", bad["error"])
        with mock.patch.object(llm, "in_container", return_value=True):
            self.assertIn("--host 0.0.0.0", llm.check(llm.LLAMACPP, "http://127.0.0.1:9")["error"])

    def test_check_and_api_key(self):
        r = llm.check(llm.LLAMACPP, self.url)
        self.assertTrue(r["ok"], r)
        self.assertEqual(r["version"], "b6200-abc1234")
        fake_llamacpp.API_KEY = "sekret"
        self.assertFalse(llm.check(llm.LLAMACPP, self.url)["ok"])
        with mock.patch.dict(os.environ, {"ASK_LLAMACPP_API_KEY": "sekret"}):
            self.assertTrue(llm.check(llm.LLAMACPP, self.url)["ok"])
            self.assertTrue(llm.client(self.cfg).models()["ok"])

    def test_performance_view(self):
        host = {"ok": True, "llamacpp": {"processes": 1, "cpu_pct": 80.0, "rss": 19 * 2**30}}
        v = perf.lmstudio_view(self.cfg, host, "llamacpp")
        self.assertTrue(v["ok"])
        self.assertEqual(len(v["models"]), 2)
        self.assertEqual(v["models"][0]["context"], 32768)
        self.assertEqual(v["mem_from"], "models")
        self.assertEqual(v["procs"]["processes"], 1)
        v = perf.lmstudio_view({**self.cfg, "llamacpp_url": "http://127.0.0.1:9"}, None, "llamacpp")
        self.assertFalse(v["ok"])


class RouterFormat(unittest.TestCase):
    """llama-server in router mode (the Llama app): per-model status, args, preset, context_length, memory."""
    ROWS = [
        {"id": "ggml-org/Qwen3.8-27B-GGUF:Q8_0", "tags": ["chat"], "object": "model",
         "status": {"value": "loaded", "args": ["llama", "serve", "--host", "127.0.0.1", "--ctx-size", "65536", "--model", "x.gguf"]},
         "context_length": 262144,
         "memory": {"min": {"devices": [{"kind": "device", "model": 27233908736}, {"kind": "host", "model": 1350860800}]}}},
        {"id": "ggml-org/gemma-4-26B-A4B-it-GGUF:Q8_0", "tags": ["chat"],
         "status": {"value": "unloaded", "preset": "[x]\nctx-size = 4096\n"}, "context_length": 262144},
        {"id": "ggml-org/gpt-oss-20b-GGUF:MXFP4", "tags": ["chat"], "status": {"value": "unloaded"}, "context_length": 131072},
        {"id": "nomic-embed", "tags": ["embedding"], "status": {"value": "unloaded"}},
    ]

    def test_router_models(self):
        c = llm.LlamaCpp("http://127.0.0.1:9")
        with mock.patch.object(c, "_list", return_value=self.ROWS), mock.patch.object(c, "_props", return_value={}):
            m = {x["label"]: x for x in c.models()}
            q = m["ggml-org/Qwen3.8-27B-GGUF:Q8_0"]
            self.assertEqual((q["context"], q["parameter_size"], q["loaded"]), (65536, "27B", True))
            self.assertEqual(q["size"], 27233908736 + 1350860800)
            g = m["ggml-org/gemma-4-26B-A4B-it-GGUF:Q8_0"]
            self.assertEqual((g["context"], g["parameter_size"], g["loaded"]), (4096, "26B", False))
            self.assertEqual(m["ggml-org/gpt-oss-20b-GGUF:MXFP4"]["parameter_size"], "20B")
            self.assertEqual(m["ggml-org/gpt-oss-20b-GGUF:MXFP4"]["context"], 131072)
            self.assertEqual(m["nomic-embed"]["kind"], "embedding")
            rows = c.loaded()
            self.assertEqual([r["name"] for r in rows], ["ggml-org/Qwen3.8-27B-GGUF:Q8_0"])
            self.assertEqual((rows[0]["quant"], rows[0]["context"], rows[0]["max_context"]), ("Q8_0", 65536, 262144))


class HostHeader(unittest.TestCase):
    def test_localhost_kept_as_host_in_container(self):
        with mock.patch.object(llm, "in_container", return_value=True):
            c = llm.LlamaCpp("http://127.0.0.1:9931")
            self.assertEqual(c.url, "http://host.docker.internal:9931")
            self.assertEqual(c.headers["Host"], "localhost:9931")
            self.assertNotIn("Host", llm.LlamaCpp("http://mac.lan:9931").headers)
        with mock.patch.object(llm, "in_container", return_value=False):          # not in a container
            self.assertNotIn("Host", llm.LlamaCpp("http://127.0.0.1:9931").headers)


AGENT = HERE / "agent" / "ask-host-agent.py"


@unittest.skipIf(not AGENT.exists(), "ask/agent not in this copy")
class AgentProcesses(unittest.TestCase):
    def test_llama_server_counted_apart_from_lm_studio(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("ask_host_agent_ll", AGENT)
        agent = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(agent)
        ps = "\n".join([
            "  101  12.0 204800 /Applications/Ollama.app/Contents/Resources/ollama",
            "  102 300.0 19000000 /opt/homebrew/bin/llama-server",
            "  103   1.0 2048 /Users/dale/.lmstudio/extensions/backends/llama.cpp-mac-arm64/llama-server",
            "  104   0.5 4096 /usr/local/bin/llama-swap",
        ])
        ll = agent.parse_ps(ps, agent.is_llamacpp)
        self.assertEqual((ll["processes"], ll["cpu_pct"]), (2, 300.5))
        self.assertEqual(agent.parse_ps(ps, agent.is_lmstudio)["processes"], 1)


if __name__ == "__main__":
    unittest.main()
