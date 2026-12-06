"""The AI layer, with the network replaced: every kind of service is asked correctly and its answer is read
correctly. Nothing leaves this machine and no key is needed."""
import json
import os
import sys
import tempfile
from unittest.mock import patch

os.environ["PEAKCUT_DATA"] = tempfile.mkdtemp(prefix="pc-ai-")
os.environ["DATABASE_URL"] = ""
os.environ.update(PEAKCUT_AI_PROVIDER="gemini", PEAKCUT_AI_MODELS="model-a, model-b", PEAKCUT_AI_KEY="test-key-123456", PEAKCUT_AI_BASE_URL="")
sys.path.insert(0, ".")
from studio import ai, auth, brain, config, ctx, db, usage  # noqa: E402

db.init()
fails = []


def check(name, ok, extra=""):
    print(("PASS " if ok else "FAIL ") + name + (f"  {extra}" if extra and not ok else ""))
    ok or fails.append(name)


class Reply:
    def __init__(self, status, data):
        self.status_code, self._data, self.text = status, data, json.dumps(data)

    def json(self):
        return self._data


CLIP = {"start": 1, "end": 20, "score": 80, "hook": "WOW", "title": "t", "description": "d", "hashtags": ["a"], "reason": "r"}
seen = []


def fake_post(url, json=None, headers=None, timeout=None, **_k):  # noqa: A002
    seen.append((url, json, headers or {}))
    if url.endswith(":generateContent"):
        return Reply(200, {"candidates": [{"content": {"parts": [{"text": globals()["json_text"]([CLIP])}]}}],
                           "usageMetadata": {"promptTokenCount": 100, "totalTokenCount": 130}})
    if url.endswith("/chat/completions"):
        if "temperature" in json:                      # a model that refuses an extra setting: asked again without it
            return Reply(400, {"error": {"message": "temperature is not supported"}})
        return Reply(200, {"choices": [{"message": {"content": "```json\n" + globals()["json_text"]({"items": [CLIP]}) + "\n```"}}],
                           "usage": {"prompt_tokens": 90, "completion_tokens": 20}})
    if url.endswith("/messages"):
        return Reply(200, {"content": [{"type": "text", "text": "Here you go: " + globals()["json_text"]({"items": [CLIP]})}],
                           "usage": {"input_tokens": 70, "output_tokens": 10}})
    return Reply(404, {})


def json_text(x):
    return json.dumps(x)


ai.httpx.post = fake_post


def use(provider, base=""):
    config.AI_PROVIDER, config.AI_BASE_URL = provider, base
    seen.clear()


use("gemini")
out, sent, wrote = ai.call("model-a", "hello", brain.SCHEMA)
check("gemini: answer and tokens", out == [CLIP] and (sent, wrote) == (100, 30), str((out, sent, wrote)))
check("gemini: key in the header, schema passed as is", seen[0][2].get("x-goog-api-key") == "test-key-123456"
      and seen[0][1]["generationConfig"]["responseSchema"] is brain.SCHEMA and seen[0][0].endswith("/model-a:generateContent"))

for name, host in (("openai", "api.openai.com"), ("xai", "api.x.ai"), ("grok", "api.x.ai"), ("groq", "api.groq.com"), ("openrouter", "openrouter.ai")):
    use(name)
    out, sent, wrote = ai.call("model-a", "hello", brain.SCHEMA)
    check(f"{name}: answer unwrapped from a code fence, tokens read", out == [CLIP] and (sent, wrote) == (90, 20), str((out, sent, wrote)))
    check(f"{name}: right address, key as a bearer token", host in seen[0][0] and seen[0][2].get("Authorization") == "Bearer test-key-123456")
check("a refused extra setting is dropped and asked again", len(seen) == 2 and "temperature" not in seen[1][1])
check("the schema is told in the prompt for chat models", '"type": "array"' in seen[1][1]["messages"][0]["content"])

use("anthropic")
out, sent, wrote = ai.call("model-a", "hello", brain.SCHEMA)
check("anthropic: answer found inside a sentence, tokens read", out == [CLIP] and (sent, wrote) == (70, 10), str((out, sent, wrote)))
check("anthropic: key and version headers", seen[0][2].get("x-api-key") == "test-key-123456" and "anthropic-version" in seen[0][2])

use("custom", "http://127.0.0.1:1234/v1")
out, _s, _w = ai.call("model-a", "hello", brain.SCHEMA)
check("custom: uses the address from settings", seen[0][0] == "http://127.0.0.1:1234/v1/chat/completions" and out == [CLIP])

use("custom")
check("custom without an address is not ready", not ai.ready())
use("nonsense")
check("an unknown provider is not ready", not ai.ready())
use("ollama")
os.environ["PEAKCUT_AI_KEY"] = ""
config._kept.clear()
check("ollama needs no key", ai.ready() and ai.label().startswith("Ollama"))
out, _s, _w = ai.call("model-a", "hello", brain.SCHEMA)
check("ollama: no key header is sent", "Authorization" not in seen[0][2] and out == [CLIP])
use("gemini")
check("gemini without a key is not ready", not ai.ready())
os.environ["PEAKCUT_AI_KEY"] = "test-key-123456"
config._kept.clear()

# ---- the whole path: a call is made for a user and shows up in their usage, and only theirs
u1, _ = auth._create("ai-one@example.com", "One", password_hash="x")
u2, _ = auth._create("ai-two@example.com", "Two", password_hash="x")
words = [{"w": f"word{i}", "s": i * 0.5, "e": i * 0.5 + 0.4} for i in range(120)]
with ctx.as_user(u1.id):
    usage.set_context(None, "A test video")
    import numpy as np
    clips, info = brain.find_clips(words, np.zeros(60), 60.0, title="T", uploader="U")
    check("clips come back through the whole path", len(clips) == 1 and clips[0]["hook"] == "Wow" and info["model"] == "model-a", str((clips, info)))
    s = usage.summary({})
    check("the call is in this user's usage", s["calls_total"] == 1 and s["tokens_total"] == 130 and s["recent"][0]["where"] == "A test video", str(s))
    check("usage says which AI is set", s["ready"] and s["provider"] == "Gemini" and s["model"] == "model-a")
with ctx.as_user(u2.id):
    check("another user sees none of it", usage.summary({})["calls_total"] == 0)

# ---- Gemini: Find models -> Save and test with a discovered model
GEM = "https://generativelanguage.googleapis.com/v1beta/models"
LISTING = {"models": [
    {"name": "models/gemini-2.5-flash", "supportedGenerationMethods": ["generateContent", "countTokens"]},
    {"name": "models/gemma-3-27b-it", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-2.5-flash-preview-tts", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/gemini-2.5-flash-image-preview", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/aqa", "supportedGenerationMethods": ["generateContent"]},
    {"name": "models/embedding-001", "supportedGenerationMethods": ["embedContent"]},
    {"name": "models/imagen-4.0-generate-001", "supportedGenerationMethods": ["predict"]}]}
use("gemini")
real_get, real_post_fn = ai.httpx.get, ai.httpx.post
ai.httpx.get = lambda url, **k: Reply(200, LISTING)
found = ai.list_models("gemini", with_key="test-key-123456")
check("gemini discovery lists only text generation models, bare ids",
      found == ["gemini-2.5-flash", "gemma-3-27b-it"], str(found))
ai.save("gemini", found[0], "", "test-key-123456")
seen.clear()
ai.httpx.post = fake_post
res = ai.test()
check("save and test with a discovered gemini model reaches the same /v1beta/models/<id> address",
      res["ok"] and seen[0][0] == f"{GEM}/gemini-2.5-flash:generateContent", str((res, seen[:1])))
ai.save("gemini", "models/gemini-2.5-flash", "", None)
seen.clear()
ai.test()
check("a models/ prefix is not doubled in the address", seen[0][0] == f"{GEM}/gemini-2.5-flash:generateContent", seen[0][0])

# Discovered models that reject responseSchema (e.g. Gemma) fall back to prompt JSON
schema_calls = []
def fake_gemma_post(url, json=None, headers=None, timeout=None):
    schema_calls.append(json)
    if "generationConfig" in (json or {}):
        return Reply(400, {"error": {"code": 400, "message": "JSON mode is not enabled for models/gemma-3-27b-it"}})
    return Reply(200, {"candidates": [{"content": {"parts": [{"text": '{"items": ["ok"]}'}]}}],
                       "usageMetadata": {"promptTokenCount": 8, "totalTokenCount": 12}})
ai.save("gemini", "gemma-3-27b-it", "", None)
ai.httpx.post = fake_gemma_post
gemma_res = ai.test()
check("discovered gemini model without responseSchema support succeeds via prompt JSON fallback",
      gemma_res["ok"] and len(schema_calls) == 2, str((gemma_res, len(schema_calls))))

def explained(text):
    return ai.explain(ai.AIError(text))


def httpx_err(kind):
    import ssl as _ssl
    if kind == "SSLCertVerificationError":
        try:
            raise _ssl.SSLCertVerificationError(1, "certificate verify failed: unable to get local issuer certificate")
        except _ssl.SSLCertVerificationError as inner:
            try:
                raise ai.httpx.ConnectError("connect failed") from inner
            except ai.httpx.ConnectError as outer:
                return outer
    raise AssertionError(kind)
check("a real unknown model (404) still names the model",
      "doesn't know the model" in explained("HTTP 404 models/gemini-old is not found for API version v1beta, or is not supported for generateContent"))
check("a retired or new-user-restricted model (404) says it is retired rather than unknown",
      "retired" in explained("HTTP 404 This model models/gemini-2.0-flash is no longer available to new users. Please update your code to use a newer model."))
check("a 400 'API key not found' is a key problem, not an unknown model",
      "refused the key" in explained('HTTP 400 {"error": {"code": 400, "message": "API key not found. Please pass a valid API key.", "status": "INVALID_ARGUMENT"}}'))
check("a stray 404 inside another error is not an unknown model",
      "doesn't know" not in explained('HTTP 400 {"error": {"message": "Invalid JSON payload at contents[404]", "status": "INVALID_ARGUMENT"}}'))
check("a 400 about the request itself is not called an unknown model",
      "doesn't know" not in explained('HTTP 400 {"error": {"message": "Invalid value at generation_config.response_schema", "status": "INVALID_ARGUMENT"}}'))
check("a 404 that is not about a model is not called an unknown model",
      "doesn't know" not in explained('HTTP 404 {"error": {"message": "Method not allowed for this path"}}'))
check("quota is still quota", "limit" in explained('HTTP 429 {"error": {"status": "RESOURCE_EXHAUSTED"}}'))

# ---- time limits: PEAKCUT_AI_TIMEOUT is used when no explicit timeout is passed, and fallbacks share one budget
check("bad timeout values in .env fall back instead of breaking",
      config._env_seconds("PEAKCUT_DOES_NOT_EXIST", 180.0) == 180.0 and
      (os.environ.update(PEAKCUT_BAD_TIMEOUT="abc"), config._env_seconds("PEAKCUT_BAD_TIMEOUT", 180.0))[1] == 180.0)

timeouts_seen = []
ai.save("lmstudio", "local-model", "http://127.0.0.1:1234/v1", "")


def timeout_post(url, json=None, headers=None, timeout=None):
    timeouts_seen.append(timeout)
    return Reply(200, {"choices": [{"finish_reason": "stop", "message": {"content": '["ok"]'}}],
                       "usage": {"prompt_tokens": 5, "completion_tokens": 2}})


ai.httpx.post = timeout_post
old_limit = config.AI_TIMEOUT
try:
    config.AI_TIMEOUT = 600.0
    ai.call("local-model", "hi", {"type": "ARRAY", "items": {"type": "STRING"}})
    ai.call("local-model", "hi", {"type": "ARRAY", "items": {"type": "STRING"}}, timeout=45)
finally:
    config.AI_TIMEOUT = old_limit
check("configured AI timeout is used and an explicit live timeout wins",
      len(timeouts_seen) == 2 and abs(timeouts_seen[0] - 600.0) < 0.5 and abs(timeouts_seen[1] - 45.0) < 0.5, str(timeouts_seen))


def slow_refusal_post(url, json=None, headers=None, timeout=None):
    timeouts_seen.append(timeout)
    import time as _t
    _t.sleep(0.03)
    return Reply(400, {"error": {"message": "response_format is not supported"}})


timeouts_seen.clear()
ai.httpx.post = slow_refusal_post
try:
    ai.call("local-model", "hi", {"type": "ARRAY"}, timeout=0.05)
except Exception as e:
    err = type(e).__name__
check("parameter fallbacks share one deadline instead of multiplying the timeout",
      len(timeouts_seen) <= 2 and all(t <= 0.05 for t in timeouts_seen), str((err, timeouts_seen)))

ctx_calls = []


def context_refusal_post(url, json=None, headers=None, timeout=None):
    ctx_calls.append(json)
    return Reply(400, {"error": {"message": "Trying to keep the first 4096 tokens when context length exceeded"}})


ai.httpx.post = context_refusal_post
try:
    ai.call("local-model", "hi", {"type": "ARRAY"})
    ctx_err = ""
except ai.AIError as e:
    ctx_err = ai.explain(e)
check("a context-length 400 is sent only once, not three times", len(ctx_calls) == 1, str(len(ctx_calls)))
check("a context-length 400 says to raise LM Studio's context length",
      "16384" in ctx_err and "context window" in ctx_err and "doesn't know" not in ctx_err, ctx_err)

# ---- reasoning models, <think> blocks and typed content parts
for label, msg in (
    ("reasoning_content string", {"content": "", "reasoning_content": 'thinking...\n["ok"]'}),
    ("reasoning part list", {"content": None, "reasoning": [{"type": "reasoning", "text": "hmm"}, {"type": "text", "text": ' ["ok"]'}]}),
    ("typed content parts", {"content": [{"type": "text", "text": '["ok"]'}]}),
    ("think block before JSON", {"content": "<think>let me think about { this }</think>\n```json\n[\"ok\"]\n```"}),
):
    ai.httpx.post = lambda url, json=None, headers=None, timeout=None, _m=msg: Reply(
        200, {"choices": [{"finish_reason": "stop", "message": _m}], "usage": {"prompt_tokens": 7, "completion_tokens": 9}})
    got, s_tok, w_tok = ai.call("local-model", "hi", {"type": "ARRAY"})
    check(f"openai-compatible: {label} still yields JSON", got == ["ok"] and (s_tok, w_tok) == (7, 9), str(got))

sse = Reply(200, {})
sse.json = lambda: (_ for _ in ()).throw(ValueError("not json"))
sse.text = 'data: {"choices":[{"delta":{"reasoning_content":"[\\"ok"}}]}\n\ndata: {"choices":[{"delta":{"reasoning_content":"\\"]"}}],"usage":{"prompt_tokens":3,"completion_tokens":4}}\n\ndata: [DONE]\n'
ai.httpx.post = lambda *a, **k: sse
got, s_tok, w_tok = ai.call("local-model", "hi", {"type": "ARRAY"})
check("SSE stream carrying only reasoning_content still yields JSON", got == ["ok"] and w_tok == 4, str(got))

# ---- cut-off / non-JSON 200 answers become Unreadable with tokens, so ask_ai counts them and retries
attempts = []


def cut_then_ok(model, prompt, schema, timeout=None, *a, **k):
    attempts.append(model)
    if len(attempts) == 1:
        return ai._parse_answer('["unfin', "length", 120, 40)
    return ["ok"], 10, 5


with ctx.as_user(u1.id), patch.object(ai, "current", return_value={
        "provider": "lmstudio", "models": ["local-model"], "base_url": "http://127.0.0.1:1234/v1", "key": ""}), \
        patch.object(config, "ai_ready", return_value=True), patch.object(ai, "call", side_effect=cut_then_ok):
    before = usage.summary({})["tokens_total"]
    got, _m, _spent = brain.ask_ai("hi", {"type": "ARRAY"}, purpose="Diag test")
    after = usage.summary({})["tokens_total"]
check("a cut-off 200 answer is retried by ask_ai", got == ["ok"] and len(attempts) == 2, str(attempts))
check("tokens of the unreadable first try are still recorded in usage", after - before == 120 + 40 + 10 + 5, str((before, after)))
try:
    ai._parse_answer('["unfin', "length", 120, 40)
    unreadable = None
except ai.Unreadable as e:
    unreadable = e
check("cut-off 200 raises Unreadable carrying sent/wrote",
      unreadable is not None and (unreadable.sent, unreadable.wrote) == (120, 40) and "ran out of output tokens" in str(unreadable))

# ---- explain(): every real AI failure gets an actionable reason, without keys or local paths
ai.save("openrouter", "some/model", "", "sk-or-v1-secretabcdef1234567890")
msgs = {
    "402 credit": ai.explain(ai.AIError("HTTP 402 {\"error\":{\"message\":\"Insufficient credits\"}}")),
    "generic 400": ai.explain(ai.AIError('HTTP 400 {"error":{"message":"Bad weight in C:\\\\peakcut-data\\\\tmp\\\\a.json"}}')),
    "wrapped SSL": ai.explain(httpx_err("SSLCertVerificationError")),
    "proxy": ai.explain(ai.httpx.ProxyError("403 Forbidden")),
    "cloud timeout": ai.explain(ai.httpx.ReadTimeout("timed out")),
    "unreadable": ai.explain(ai.Unreadable("The AI returned an empty answer.", 10, 20)),
    "fallback AIError": ai.explain(ai.AIError("Unexpected reply with key sk-or-v1-secretabcdef1234567890")),
}
check("402 says out of credit", "out of credit" in msgs["402 credit"], msgs["402 credit"])
check("generic 400 shows provider message, hides file path, never says unknown model",
      "Bad weight" in msgs["generic 400"] and "peakcut-data" not in msgs["generic 400"]
      and "doesn't know" not in msgs["generic 400"], msgs["generic 400"])
check("wrapped SSL error explains certificate/clock/antivirus", "certificate" in msgs["wrapped SSL"], msgs["wrapped SSL"])
check("proxy error mentions NO_PROXY", "NO_PROXY" in msgs["proxy"], msgs["proxy"])
check("cloud timeout names the time limit", "too long" in msgs["cloud timeout"] and "PEAKCUT_AI_TIMEOUT" in msgs["cloud timeout"], msgs["cloud timeout"])
check("Unreadable explains non-JSON answer", "usable JSON" in msgs["unreadable"], msgs["unreadable"])
check("no explanation ever leaks an API key", all("secretabcdef" not in v and "test-key-123456" not in v for v in msgs.values()), str(msgs))

ai.save("lmstudio", "local-model", "", "")
local_refused = ai.explain(ai.httpx.ConnectError("[WinError 10061] No connection could be made because the target machine actively refused it"))
check("LM Studio connection refused says Start Server, not 'internet connection'",
      "Start Server" in local_refused and "internet connection" not in local_refused, local_refused)
local_slow = ai.explain(ai.httpx.ReadTimeout(""))
check("LM Studio timeout names PEAKCUT_AI_TIMEOUT and smaller model advice",
      "PEAKCUT_AI_TIMEOUT" in local_slow and "600" in local_slow, local_slow)
check("unrelated plain strings are still not guessed at", ai.explain("something odd") == "")

ai.httpx.get, ai.httpx.post = real_get, real_post_fn

print("ALL PASSED" if not fails else f"{len(fails)} failed")
import shutil  # noqa: E402
db.engine.dispose()
shutil.rmtree(os.environ["PEAKCUT_DATA"], ignore_errors=True)
sys.exit(1 if fails else 0)
