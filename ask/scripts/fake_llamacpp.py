"""A stand-in for llama.cpp's llama-server, for tests without llama.cpp.

    python ask/scripts/fake_llamacpp.py            # listens on 127.0.0.1:9931

Only what vCommunity Ask uses: GET /v1/models (with llama-server's meta block), GET /props,
GET /health, POST /v1/embeddings and streamed POST /v1/chat/completions. Chat and embeddings
are LM Studio's stand-in (fake_lmstudio.py): llama-server speaks the same OpenAI-style API.
An Authorization: Bearer header is checked when API_KEY is set."""

from __future__ import annotations

import sys

import fake_lmstudio

MODELS = [
    {"id": "gemma-4-31b-it-Q4_K_M.gguf", "object": "model", "owned_by": "llamacpp",
     "meta": {"vocab_type": 2, "n_vocab": 262144, "n_ctx_train": 131072, "n_embd": 5376,
              "n_params": 30700000000, "size": 18800000000}},
    {"id": "nomic-embed-text-v1.5.Q8_0.gguf", "object": "model", "owned_by": "llamacpp",
     "meta": {"n_ctx_train": 2048, "n_params": 136000000, "size": 146000000}},
]
PROPS = {"default_generation_settings": {"n_ctx": 32768}, "total_slots": 1, "build_info": "b6200-abc1234"}
API_KEY = ""


class H(fake_lmstudio.H):
    MODELS = MODELS                  # the models do_POST (chat, embeddings) answers for

    def _authorized(self) -> bool:
        if API_KEY and self.headers.get("Authorization") != f"Bearer {API_KEY}":
            self._json({"error": {"code": 401, "message": "Invalid API Key", "type": "authentication_error"}}, 401)
            return False
        return True

    def do_GET(self):
        if self.path == "/health":
            return self._json({"status": "ok"})
        if not self._authorized():
            return
        if self.path == "/v1/models":
            return self._json({"object": "list", "data": MODELS})
        if self.path == "/props":
            return self._json(PROPS)
        if self.path == "/_last":
            return self._json(fake_lmstudio.LAST)
        self._json({"error": "not found"}, 404)

    def do_POST(self):
        if not self._authorized():
            return
        super().do_POST()


if __name__ == "__main__":
    from http.server import ThreadingHTTPServer
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 9931
    print(f"fake llama-server on http://127.0.0.1:{port}")
    ThreadingHTTPServer(("127.0.0.1", port), H).serve_forever()
