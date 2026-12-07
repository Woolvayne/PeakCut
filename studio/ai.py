"""Talking to the AI service. You bring your own key, and choose the service and model in the dashboard
(the AI page) or in .env. What is saved from the dashboard is kept in ai.json in the data folder and wins.

    PEAKCUT_AI_PROVIDER   gemini | openai | xai | groq | openrouter | anthropic | ollama | custom
    PEAKCUT_AI_MODELS     one or more model ids, comma separated, tried in this order
    PEAKCUT_AI_KEY        your key (or PEAKCUT_AI_KEY_FILE, a file holding it)
    PEAKCUT_AI_BASE_URL   only for "custom" (any service that speaks the OpenAI chat format), or to override

Every service is asked for the same thing: JSON that follows a small schema. Gemini takes the schema directly.
The others are told the schema in the prompt and asked for a JSON object, which works with any chat model.

One picture can also be shown (`see`), which is how the webcam is looked for on a gaming stream. A model that
cannot look at pictures answers with something else, and that is simply taken as "it did not look".

Gemini can also listen to sound (`hear`, `word_times`): a decided clip then gets its exact cut and its captions from
the audio itself. Every other service returns None there, and the local speech-to-text result is used as it is.
These optional .env settings only apply while the service is the one .env names:
    PEAKCUT_AI_AUDIO_MODELS   models that listen (default: the usual models)
    PEAKCUT_AI_FIX_MODELS     cheaper models for proofreading captions (default: the usual models)
    PEAKCUT_AI_FIX_THINKING   Gemini thinking budget (a number) or level (a word) for those
    PEAKCUT_AI_TIMING_MODEL   Gemini speech-to-text model that times every word in any language (off when empty)"""
import base64
import hashlib
import json
import math
import os
import re
import ssl
import threading
import time
from urllib.parse import urlparse

import httpx

from . import config

# name -> (label shown on the pages, address, how it is spoken to, where to get a key, an example model id)
PROVIDERS = {
    "gemini": ("Gemini", "https://generativelanguage.googleapis.com/v1beta/models", "gemini", "https://aistudio.google.com/apikey", "gemini-2.5-flash"),
    "openai": ("OpenAI", "https://api.openai.com/v1", "openai", "https://platform.openai.com/api-keys", "gpt-4o-mini"),
    "xai": ("Grok", "https://api.x.ai/v1", "openai", "https://console.x.ai", "grok-4"),
    "groq": ("Groq", "https://api.groq.com/openai/v1", "openai", "https://console.groq.com/keys", "llama-3.3-70b-versatile"),
    "openrouter": ("OpenRouter", "https://openrouter.ai/api/v1", "openai", "https://openrouter.ai/keys", "google/gemini-2.5-flash"),
    "anthropic": ("Claude", "https://api.anthropic.com/v1", "anthropic", "https://console.anthropic.com", ""),
    "deepseek": ("DeepSeek", "https://api.deepseek.com/v1", "openai", "https://platform.deepseek.com/api_keys", "deepseek-chat"),
    "mistral": ("Mistral", "https://api.mistral.ai/v1", "openai", "https://console.mistral.ai/api-keys", "mistral-small-latest"),
    "together": ("Together AI", "https://api.together.xyz/v1", "openai", "https://api.together.ai/settings/api-keys", ""),
    "fireworks": ("Fireworks AI", "https://api.fireworks.ai/inference/v1", "openai", "https://fireworks.ai/account/api-keys", ""),
    "cerebras": ("Cerebras", "https://api.cerebras.ai/v1", "openai", "https://cloud.cerebras.ai", ""),
    "nvidia": ("NVIDIA", "https://integrate.api.nvidia.com/v1", "openai", "https://build.nvidia.com", ""),
    "moonshot": ("Moonshot (Kimi)", "https://api.moonshot.ai/v1", "openai", "https://platform.moonshot.ai/console/api-keys", ""),
    "qwen": ("Qwen (Alibaba)", "https://dashscope-intl.aliyuncs.com/compatible-mode/v1", "openai", "https://bailian.console.alibabacloud.com", "qwen-plus"),
    "lmstudio": ("LM Studio (on this machine)", "http://127.0.0.1:1234/v1", "openai", "https://lmstudio.ai", ""),
    "ollama": ("Ollama (on this machine)", "http://127.0.0.1:11434/v1", "openai", "https://ollama.com", "llama3.1"),
    "custom": ("Custom (OpenAI-compatible)", "", "openai", "", ""),
}
ALIASES = {"google": "gemini", "grok": "xai", "claude": "anthropic", "local": "ollama"}
NO_KEY = {"ollama", "lmstudio", "custom"}       # a model running on your own machine needs no key

# ---------------------------------------------------------------- the settings in use
_lock = threading.Lock()
_saved = {"at": None, "data": {}}


def _file():
    return config.DATA_DIR / "ai.json"


def _from_dashboard() -> dict:
    """What was saved from the dashboard, read again only when the file changes."""
    f = _file()
    try:
        at = f.stat().st_mtime_ns
    except OSError:
        at = 0
    if _saved["at"] != at:
        try:
            data = json.loads(f.read_text(encoding="utf-8")) if at else {}
        except (OSError, ValueError):
            data = {}
        _saved.update(at=at, data=data if isinstance(data, dict) else {})
    return _saved["data"]


def current() -> dict:
    """Provider, models, address and key: what the dashboard saved, or else what .env says."""
    d = _from_dashboard()
    p = str(d.get("provider") or config.AI_PROVIDER or "").strip().lower()
    return {"provider": ALIASES.get(p, p),
            "models": list(d["models"]) if d.get("provider") else list(config.AI_MODELS),
            "base_url": (str(d.get("base_url") or "") if d.get("provider") else config.AI_BASE_URL).rstrip("/"),
            "key": str(d["key"]) if d.get("provider") and "key" in d else config.ai_key()}


def provider() -> str:
    return current()["provider"]


def models() -> list:
    return current()["models"]


def key() -> str:
    return current()["key"]


def label() -> str:
    return PROVIDERS.get(provider(), ("",))[0]


def base_url() -> str:
    c = current()
    return c["base_url"] or PROVIDERS.get(c["provider"], ("", ""))[1]


def ready() -> bool:
    c = current()
    return bool(c["provider"] in PROVIDERS and c["models"] and base_url() and (c["key"] or c["provider"] in NO_KEY))


def public() -> dict:
    """What the settings page may see. The key itself never leaves the server: only whether there is one, and
    its last four characters so the owner can tell which key it is."""
    c = current()
    return {"provider": c["provider"], "models": c["models"], "base_url": c["base_url"], "has_key": bool(c["key"]),
            "key_hint": c["key"][-4:] if len(c["key"]) >= 12 else "", "ready": ready(), "label": label(),
            "saved_here": bool(_from_dashboard().get("provider")),
            "providers": [{"id": k, "label": v[0], "address": v[1], "needs_key": k not in NO_KEY, "key_url": v[3], "example": v[4]}
                          for k, v in PROVIDERS.items()]}


def save(provider_id: str, model_ids, address: str = "", new_key=None) -> dict:
    """Save the choice made in the dashboard. `new_key` None keeps the key that is already there (the page never
    has it to send back); an empty string removes it."""
    p = ALIASES.get(str(provider_id or "").strip().lower(), str(provider_id or "").strip().lower())
    if p not in PROVIDERS:
        raise ValueError("Choose one of the AI services in the list.")
    if isinstance(model_ids, str):
        model_ids = model_ids.split(",")
    ms = [str(m).strip()[:120] for m in (model_ids or []) if str(m).strip()][:5]
    if not ms:
        raise ValueError("Enter the model to use.")
    if any(not re.fullmatch(r"[\w.\-:/@]+", m) for m in ms):
        raise ValueError("A model id has letters, digits and . - : / only.")
    address = str(address or "").strip().rstrip("/")[:300]
    if address and not re.fullmatch(r"https?://[^\s]+", address):
        raise ValueError("The address has to start with http:// or https://")
    if p == "custom" and not address:
        raise ValueError("A custom service needs its address, for example http://127.0.0.1:1234/v1")
    old = current()
    k = old["key"] if new_key is None and old["provider"] == p else str(new_key or "").strip()[:400]
    if not k and p not in NO_KEY:
        raise ValueError("Paste the key for this service.")
    with _lock:
        f = _file()
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"provider": p, "models": ms, "base_url": address, "key": k}), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)        # the key is only for whoever runs the server
        except OSError:
            pass
        tmp.replace(f)
        _saved["at"] = None
    return public()


def remove_key() -> dict:
    """Forget the key. The service and model stay chosen; an empty key is saved, so one in .env isn't used either."""
    c = current()
    with _lock:
        f = _file()
        tmp = f.with_suffix(".tmp")
        tmp.write_text(json.dumps({"provider": c["provider"], "models": c["models"], "base_url": c["base_url"], "key": ""}), encoding="utf-8")
        tmp.replace(f)
        _saved["at"] = None
        _checked.clear()
    clear_problem()
    return public()


def list_models(provider_id=None, address=None, with_key=None) -> list:
    """The model ids a service offers, so the settings page can show a list to pick from."""
    c = current()
    p = ALIASES.get(str(provider_id or c["provider"]).lower(), str(provider_id or c["provider"]).lower())
    if p not in PROVIDERS:
        raise ValueError("Choose one of the AI services in the list.")
    k = str(with_key or "").strip() or (c["key"] if c["provider"] == p else "")
    base = str(address or "").strip().rstrip("/") or (c["base_url"] if c["provider"] == p else "") or PROVIDERS[p][1]
    if not base:
        raise ValueError("Enter the service's address first.")
    how = PROVIDERS[p][2]
    if how == "gemini":
        r = httpx.get(base, params={"pageSize": 200}, headers={"x-goog-api-key": k},
                      timeout=min(10.0, config.AI_MODELS_TIMEOUT))
    elif how == "anthropic":
        r = httpx.get(f"{base}/models", params={"limit": 200},
                      headers={"x-api-key": k, "anthropic-version": "2023-06-01"}, timeout=config.AI_MODELS_TIMEOUT)
    else:
        r = httpx.get(f"{base}/models", headers={"Authorization": f"Bearer {k}"} if k else {},
                      timeout=config.AI_MODELS_TIMEOUT)
    if r.status_code != 200:
        raise AIError(f"HTTP {r.status_code} {r.text[:200].replace(k or chr(0), '<key>')}")
    data = r.json()
    if how == "gemini":
        found = []
        for m in data.get("models", []):
            if "generateContent" not in (m.get("supportedGenerationMethods") or []):
                continue
            mid = m.get("name", "").split("/")[-1]
            low_id = mid.lower()
            if mid and low_id != "aqa" and not any(t in low_id for t in ("-tts", "-image", "imagen-", "veo-", "lyria-", "embedding")):
                found.append(mid)
    else:
        rows = data if isinstance(data, list) else data.get("data", [])
        found = [m.get("id", "") for m in rows if isinstance(m, dict)]
    found = sorted({m for m in found if m and _writes_text(m)}, key=_rank)[:400]
    return _usable(found, base, k) if how == "gemini" and k else found


_checked: dict = {}          # (address, key) -> (when, the models that answered), so a page visit doesn't ask again
CHECK_FOR = 3600
CHECK_WAIT = 6              # seconds the page waits for the models to answer


def _usable(found: list, base: str, k: str) -> list:
    """Google lists models a key can't use (retired ones such as the 2.5 family for newer keys, paid-only ones,
    ones for another kind of request). Each is asked for a single word, and only those that answer, or are just
    busy for the moment, are offered."""
    import time
    from concurrent.futures import ThreadPoolExecutor, wait
    mark = (base, hashlib.sha256(k.encode()).hexdigest())
    had = _checked.get(mark)
    if had and time.time() - had[0] < CHECK_FOR:
        return had[1]

    def ask(m):
        try:
            r = httpx.post(f"{base}/{_gem(m)}:generateContent", headers={"x-goog-api-key": k}, timeout=CHECK_WAIT,
                           json={"contents": [{"parts": [{"text": "ok"}]}], "generationConfig": {"maxOutputTokens": 1}})
            return r.status_code
        except httpx.HTTPError:
            return 0                        # slow to answer: not proof that it can't be used

    pool = ThreadPoolExecutor(32)
    asked = [pool.submit(ask, m) for m in found[:60]]
    done = wait(asked, timeout=CHECK_WAIT).done
    pool.shutdown(wait=False, cancel_futures=True)          # stragglers are not waited for
    codes = [f.result() if f in done else 0 for f in asked]
    good = [m for m, c in zip(found, codes) if c == 200]
    busy = [m for m, c in zip(found, codes) if c == 0 or c >= 500]
    if not good and not busy and 429 in codes:
        raise AIError("HTTP 429 The key has hit its limit for now.")
    out = good + busy
    _checked[mark] = (time.time(), out)
    return out


# Models a service lists that cannot write the text PeakCut asks for: speech, pictures, video, embeddings, safety
# checks and the like. They are left out of the list so nobody picks one by mistake.
_NOT_TEXT = ("whisper", "tts", "transcribe", "speech", "audio", "realtime", "dall-e", "image", "imagen", "veo-", "sora",
             "lyria", "banana", "robotics", "embed", "moderation", "guard", "rerank", "babbage", "davinci", "-search", "computer-use", "aqa")


def _writes_text(model_id: str) -> bool:
    low = model_id.lower()
    return not any(t in low for t in _NOT_TEXT)


def _rank(model_id: str):
    """The order models are offered in: finished models before previews and experiments, the fast and inexpensive
    kinds first (what PeakCut needs), and newer versions before older ones."""
    low = model_id.lower()
    parts = set(re.split(r"[-_/:.@\s]+", low))             # whole name parts: "gemini" must not count as "mini"
    unfinished = bool(parts & {"preview", "exp", "experimental", "beta", "alpha"})
    cheap = 0 if "flash-lite" in low or parts & {"mini", "haiku", "nano", "small", "instant", "lite", "8b"} else \
        1 if parts & {"flash", "fast", "turbo"} else 2
    nums = [float(n) for n in re.findall(r"\d+(?:\.\d+)?", low)[:2]] or [0.0]
    return (unfinished, cheap, [-n for n in nums], low)


def recommended(found: list) -> str:
    """The model to suggest from a service's list: the first one in the order above."""
    return found[0] if found else ""


def test() -> dict:
    """One tiny request with the settings in use, to prove the key, the address and the model all work."""
    ms = models()
    if not ready():
        raise ValueError("Save a service, a model and a key first.")
    import time
    for attempt in (1, 2):
        try:
            out, sent, wrote = call(ms[0], 'Answer with a JSON array that holds the single string "ok".', {"type": "ARRAY", "items": {"type": "STRING"}})
            break
        except Exception as e:
            if is_busy(e):
                if attempt == 1:
                    time.sleep(2)
                    continue
                clear_problem()                 # the service answered: the key is fine, the model is just busy
                return {"ok": True, "busy": True, "model": ms[0], "tokens": 0, "answer": ""}
            note_problem(e)                     # the warning on the pages says why
            raise
    clear_problem()
    return {"ok": True, "model": ms[0], "tokens": sent + wrote, "answer": str(out)[:80]}


class AIError(RuntimeError):
    """A failed AI call. `wait` is how many seconds the service asked us to wait before trying again, when it
    said so (a Retry-After header, or Gemini's retryDelay)."""
    def __init__(self, message, wait=None, daily=False):
        super().__init__(message)
        self.wait = wait
        self.daily = daily        # the limit is for the whole day, so waiting a minute won't help


class Unreadable(AIError):
    """The AI answered (and the service counts its tokens), but the answer can't be used: cut off, blocked, broken."""
    def __init__(self, message, sent=0, wrote=0):
        super().__init__(message)
        self.sent, self.wrote = sent, wrote


problem = {"text": "", "at": 0.0}       # why the AI last failed, for the dashboard; cleared when it answers again


def is_busy(e) -> bool:
    """The service itself is overloaded or down for the moment (HTTP 5xx): the key and the setup are fine."""
    return bool(re.search(r"\bHTTP 5\d\d\b", str(e)))


_PATH_IN_ERROR = re.compile(r"(?:[A-Za-z]:)?[\\/][^\s'\"<>]*[\\/][^\s'\"<>]+")
_SECRET_IN_ERROR = (
    (re.compile(r"sk-or-v1-[A-Za-z0-9_\-]{6,}"), "<key>"),
    (re.compile(r"gsk_[A-Za-z0-9_\-]{6,}"), "<key>"),
    (re.compile(r"sk-[A-Za-z0-9_\-]{10,}"), "<key>"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{16,}"), "<key>"),
    (re.compile(r"(?i)(bearer\s+)[A-Za-z0-9._\-]{6,}"), r"\1<key>"),
)
_CONTEXT_ERROR = re.compile(
    r"context[ _-]?length|maximum context|context window|too many tokens|reduce the length|"
    r"exceeds? the context|prompt is too long|n_ctx|input.{0,30}too long", re.I)


def _is_context_error(text: str) -> bool:
    return bool(_CONTEXT_ERROR.search(text or ""))


def _error_chain(e) -> str:
    """Nested causes too, with class names: httpx wraps ssl and socket errors inside ConnectError/ReadError."""
    if isinstance(e, str):
        return e
    parts, seen, cur = [], set(), e
    while isinstance(cur, BaseException) and id(cur) not in seen:
        seen.add(id(cur))
        parts.append(f"{type(cur).__name__}: {cur}")
        cur = cur.__cause__ or cur.__context__
    return " <- ".join(parts) or str(e)


def _has_ssl_error(e) -> bool:
    cur, seen = e, set()
    while isinstance(cur, BaseException) and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, ssl.SSLCertVerificationError):
            return True
        cur = cur.__cause__ or cur.__context__
    low = _error_chain(e).lower()
    return "certificate_verify_failed" in low or "certificate verify failed" in low


def _target_base(who: str, about: str = "") -> str:
    if not about or ALIASES.get(about, about) == provider():
        return base_url()
    return PROVIDERS.get(who, ("", ""))[1]


def _is_local_target(who: str, about: str = "") -> bool:
    if who in ("ollama", "lmstudio"):
        return True
    host = (urlparse(_target_base(who, about) or "").hostname or "").lower()
    return host in ("localhost", "127.0.0.1", "::1") or host.startswith(("192.168.", "10."))


def _clean_detail(text: str, limit: int = 200) -> str:
    """The provider's own short message, with API keys and server file paths taken out."""
    s = re.sub(r"^HTTP \d{3}\s*", "", str(text or "").strip())
    try:
        data = json.loads(s)
        if isinstance(data, dict):
            err = data.get("error")
            if isinstance(err, dict):
                s = str(err.get("message") or err.get("status") or s)
            elif isinstance(err, str):
                s = err
            elif data.get("message"):
                s = str(data["message"])
    except ValueError:
        pass
    if key():
        s = s.replace(key(), "<key>")
    for rx, repl in _SECRET_IN_ERROR:
        s = rx.sub(repl, s)
    s = re.sub(r"\s+", " ", _PATH_IN_ERROR.sub("[file]", s)).strip()
    return s[:limit].rstrip() + ("..." if len(s) > limit else "")


def explain(e, about: str = "") -> str:
    """What went wrong with an AI call, in words the owner can act on.

    Every real AI failure (an HTTP status from the service, Unreadable, AIError, or an httpx/ssl/socket error)
    gets a concrete reason. Unrelated plain strings are still left alone ("") rather than guessed at."""
    text = str(e or "")
    chain = _error_chain(e)
    low, chain_low = text.lower(), chain.lower()
    who = ALIASES.get(about, about) if about else provider()      # the service being asked about
    service = PROVIDERS.get(who, ("The AI service",))[0]
    name = (models() or ["?"])[0]
    m = re.match(r"HTTP (\d{3})\b", text)
    status = m.group(1) if m else ""
    if is_busy(e):
        return f"{service} is very busy right now. Try again in a minute, or pick another model."
    if status in ("401", "403") or "api key" in low or "api_key" in low or "unauthorized" in low or "permission" in low:
        extra = (" With OpenRouter, also check Settings -> Privacy: blocking providers that log/train can refuse "
                 "a request like this." if who == "openrouter" and status == "403" else "")
        return f"{service} refused the key. Paste a working key on the AI page.{extra}"
    if status == "402" or "insufficient credits" in low or "payment required" in low or "spending cap" in low or "spend cap" in low:
        return (f"{service} says this account is out of credit (HTTP 402). Add credit with {service} "
                "or pick another model on the AI page.")
    if "no longer available" in low or "deprecated" in low or "retired" in low or "discontinued" in low:
        return f"{service} has retired \"{name}\" (or it isn't available to new keys). Open the AI page, press Find models and pick a newer model."
    # Only a 404 that is about a model says the model is unknown. A 400 like "API key not found" or a stray
    # "404" inside some other message must not be reported as an unknown model.
    if (status == "404" and "model" in low) or (not status and ("404" in text or "not found" in low or "does not exist" in low or "unknown model" in low or "not_found" in low)) \
            or (status and "is not found for api version" in low):
        extra = (" With OpenRouter this can also mean Settings -> Privacy blocks every provider for this model."
                 if who == "openrouter" else "")
        return f"{service} doesn't know the model \"{name}\". Open the AI page, press Find models and pick one from the list.{extra}"
    if "429" in text or "quota" in low or "rate limit" in low or "exhausted" in low:
        if re.search(r"per ?day|daily|\brpd\b|\btpd\b", low):
            return (f"{service} says the key has hit its daily limit. Waiting a minute won't help: pick another model "
                    f"on the AI page, or check your plan with {service}.")
        return f"{service} says the key has hit its limit or has no credit left. Check the account with {service}, or try again later."
    if status in ("400", "422") and _is_context_error(text):
        hint = (" Load the model with a context length of at least 16384 (32768 is better) - in LM Studio that is "
                "in the model load settings under Context Length." if _is_local_target(who, about) else
                " Pick a model with a larger context window.")
        return (f"The request doesn't fit in \"{name}\"'s context window (HTTP {status}). PeakCut sends about 1,300 "
                f"tokens of rules and JSON format plus the transcript.{hint}")
    if isinstance(e, Unreadable) or "did not answer with json" in low or "answer could not be read" in low \
            or "empty answer" in low or "before finishing its json" in low:
        detail = _clean_detail(text, 160)
        return (f"{service} (\"{name}\") answered, but not with usable JSON. {detail} Use a non-reasoning instruct "
                "model (3B or larger when running locally), turn off thinking, or raise the context/output limit.")
    if _has_ssl_error(e):
        return (f"The HTTPS connection to {service} was refused because its certificate could not be verified. "
                "Check this machine's date and time, and whether antivirus or a company firewall inspects HTTPS traffic.")
    if "proxyerror" in chain_low or "proxy error" in chain_low:
        return ("A proxy server blocked the AI request. Check HTTP_PROXY/HTTPS_PROXY, and set "
                "NO_PROXY=127.0.0.1,localhost so local models (LM Studio, Ollama) are not sent through a proxy.")
    if "timeout" in chain_low or "timed out" in chain_low:
        limit = config.LIVE_AI_TIMEOUT if "live" in low else config.AI_TIMEOUT
        if _is_local_target(who, about):
            return (f"{service} (\"{name}\") took too long to answer (limit {limit:.0f}s). Local models send nothing "
                    "until loading, reading the transcript and writing JSON are all done. Load the model ahead of "
                    "time, use a smaller instruct model (3B-8B Q4_K_M), avoid rendering at the same time, or set "
                    "PEAKCUT_AI_TIMEOUT higher in .env (for example 600) and restart PeakCut.")
        return (f"{service} took too long to answer (limit {limit:.0f}s). Try again, pick a faster model, or set "
                "PEAKCUT_AI_TIMEOUT higher in .env and restart PeakCut.")
    if status in ("400", "422"):
        return f"{service} rejected the request (HTTP {status}). {_clean_detail(text)}".strip()
    if any(k in chain_low for k in ("connect", "getaddrinfo", "refused", "10061", "10054", "10053", "nodename",
                                    "servname", "nameresolutionerror", "name resolution", "remoteprotocolerror",
                                    "connection reset", "connection has been closed", "forcibly closed")):
        addr = _target_base(who, about)
        if who == "lmstudio":
            return (f"PeakCut couldn't reach LM Studio at {addr}. In LM Studio on this machine open Developer and "
                    "press Start Server (port 1234), then load a model. If LM Studio runs on another PC, turn on "
                    "'Serve on Local Network' there, allow the port in its firewall, and use that PC's IP instead "
                    "of 127.0.0.1.")
        if who == "ollama":
            return f"PeakCut couldn't reach {service} at {addr}. Check that Ollama is running."
        if _is_local_target(who, about):
            return (f"PeakCut couldn't reach the local AI service at {addr}. Check that its server is running and "
                    "that the address (including port and /v1) is right.")
        return f"PeakCut couldn't reach {service}. Check the internet connection, DNS and firewall."
    if status:
        return f"{service} returned HTTP {status}. {_clean_detail(text)}".strip()
    if isinstance(e, AIError):
        detail = _clean_detail(text)
        return f"{service} error: {detail}" if detail else f"{service} reported an unspecified error."
    return ""


def note_problem(e):
    import time
    why = explain(e)
    if why:
        problem.update(text=why, at=time.time())


def clear_problem():
    problem.update(text="", at=0.0)


def asked_wait(r) -> float | None:
    """How long the service asked us to wait, in seconds, or None when it didn't say."""
    try:
        v = (r.headers.get("retry-after") or "").strip()
        if v:
            return max(0.0, float(v))
    except (ValueError, AttributeError):
        pass
    m = re.search(r'"retryDelay"\s*:\s*"(\d+(?:\.\d+)?)s"', getattr(r, "text", "") or "")
    return float(m.group(1)) if m else None


def _fail(r, model):
    text = r.text[:300].replace(key() or "\0", "<key>")
    limited = r.status_code in (429, 503)
    raise AIError(f"HTTP {r.status_code} {text}", wait=asked_wait(r) if limited else None,
                  daily=limited and bool(re.search(r"PerDay|per day|daily", r.text or "", re.I)))


# ---------------------------------------------------------------- the schema, said in words for chat models
def _json_schema(s):
    """Gemini's schema spelling (ARRAY, OBJECT...) as ordinary JSON Schema."""
    if isinstance(s, dict):
        return {k: (v.lower() if k == "type" and isinstance(v, str) else _json_schema(v)) for k, v in s.items()}
    if isinstance(s, list):
        return [_json_schema(x) for x in s]
    return s


def _wrapped(prompt, schema):
    return (prompt + "\n\nAnswer with JSON only, no other text and no code fences: one object with a single key "
            "\"items\", whose value follows this JSON Schema:\n" + json.dumps(_json_schema(schema)))


def _json_chunks(text: str):
    """Every balanced {...} or [...] in the text, in the order they appear."""
    out, depth, start, in_str, esc = [], 0, None, False, False
    for i, ch in enumerate(text):
        if in_str:
            if esc:
                esc = False
            elif ch == "\\":
                esc = True
            elif ch == '"':
                in_str = False
            continue
        if ch == '"':
            in_str = True
        elif ch in "{[":
            if depth == 0:
                start = i
            depth += 1
        elif ch in "}]":
            depth -= 1
            if depth == 0 and start is not None:
                out.append(text[start:i + 1])
                start = None
            elif depth < 0:
                depth = 0
    return out


_THINK_BLOCK = re.compile(r"<think\b[^>]*>.*?</think\s*>", re.I | re.S)


def _text_of(value) -> str:
    """Message text whether a service sent a plain string or a list of typed parts (OpenRouter, some local servers)."""
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(_text_of(p) for p in value)
    if isinstance(value, dict):
        return _text_of(value.get("text") if value.get("text") is not None else value.get("content"))
    return ""


def _parse(text):
    """The JSON in an answer, even if the model wrapped it in a code fence, a <think> block or a sentence.

    A model that is not careful sometimes puts a sentence in front of the JSON,
    or a second object after it, or forgets a comma. The JSON is looked for
    inside the answer rather than demanded of it."""
    text = _THINK_BLOCK.sub("", _text_of(text)).strip()
    text = re.sub(r"^```(?:json)?\s*|\s*```$", "", text)
    out = None
    try:
        out = json.loads(text)
    except ValueError:
        for chunk in _json_chunks(text):
            try:
                out = json.loads(chunk)
                break
            except ValueError:
                continue
        if out is None:
            m = re.search(r"[\[{].*[\]}]", text, re.S)
            if not m:
                raise AIError("The AI did not answer with JSON.")
            try:
                out = json.loads(m.group(0))
            except ValueError:
                raise AIError("The AI did not answer with JSON.")
    if isinstance(out, dict) and "items" in out:
        out = out["items"]
    return out


def _parse_answer(text, finish_reason, sent: int, wrote: int):
    """(parsed JSON, sent, wrote) out of a 200 answer, or Unreadable carrying the tokens already counted.

    Raising Unreadable (not plain AIError) lets brain.ask_ai record the spent tokens and try again."""
    try:
        return _parse(text), sent, wrote
    except AIError as e:
        preview = re.sub(r"\s+", " ", _THINK_BLOCK.sub("", _text_of(text))).strip()[:160]
        cut = str(finish_reason or "").lower() in ("length", "max_tokens")
        if cut:
            why = "The AI ran out of output tokens before finishing its JSON."
            if preview:
                why += f" Cut off at: {preview}"
        elif not preview:
            why = "The AI returned an empty answer."
        else:
            why = f"The AI did not answer with JSON. It said: {preview}"
        raise Unreadable(why, sent, wrote) from e


# ---------------------------------------------------------------- one shared time budget per call
def _budget(timeout: float | None, default: float | None = None) -> tuple[float, float]:
    """(deadline, seconds) for one logical call. Parameter fallbacks share this budget instead of multiplying it."""
    secs = float(timeout) if timeout is not None else float(default if default is not None else config.AI_TIMEOUT)
    if not math.isfinite(secs) or secs <= 0:
        secs = config.AI_TIMEOUT
    return time.monotonic() + secs, secs


def _remaining(deadline: float, budget: float) -> float:
    # Clamp to the budget: two monotonic reads can differ by a few ulps of floating-point noise,
    # which must never violate the shared-deadline contract (every attempt never exceeds the total budget).
    left = min(deadline - time.monotonic(), budget)
    if left <= 0.05:
        raise httpx.ReadTimeout(f"The AI did not answer within its {budget:.0f}s timeout.")
    return left


def _param_refusal(text: str, fields: tuple[str, ...]) -> bool:
    """True only when a 400/422 complains about an optional field we can drop on retry.

    A context-length error or any other bad request is never fixed by dropping temperature or JSON mode,
    so it fails at once instead of being sent up to three times."""
    low = (text or "").lower()
    if _is_context_error(low) or "api key" in low or "api_key" in low:
        return False
    return any(f in low for f in fields) or bool(re.search(r"json\s*(mode|object|schema)|structured output", low))


# ---------------------------------------------------------------- one call
def call(model: str, prompt: str, schema: dict, timeout: float | None = None, temperature: float = 0.4,
         images=None, thinking: str = ""):
    """Ask one model. Returns (the parsed JSON answer, tokens sent, tokens written back).

    `timeout` is how long one answer may take. A live stream passes a short one, because a slow
    answer must not stop the recording. `images`: pictures shown with the question, as (bytes, type) pairs,
    for the models that can look at them. `thinking` is only understood by Gemini (a number is a thinking
    budget, a word a thinking level) and is left out for every other service."""
    how = PROVIDERS[provider()][2]
    if how == "gemini":
        return _gemini(model, prompt, schema, timeout, temperature, images=images, thinking=thinking)
    return {"openai": _openai, "anthropic": _anthropic}[how](model, prompt, schema, timeout, temperature, images=images)


# ---------------------------------------------------------------- Gemini only: hearing sound
# Gemini can listen to a stretch of audio: that is how a decided clip gets its exact cut and its captions from the
# sound itself, and how words in languages the local speech model doesn't know get their exact times. The other
# services can't, so these return None for them and the local transcript is used as it is.
def _env_list(name: str) -> list:
    return [m.strip() for m in os.environ.get(name, "").split(",") if m.strip()]


def _env_is_current() -> bool:
    """The extra model settings in .env belong to the service .env names. Once another one is picked in the
    dashboard, they no longer apply."""
    p = str(config.AI_PROVIDER or "").strip().lower()
    return provider() == ALIASES.get(p, p)


def can_hear() -> bool:
    """Can the AI in use listen to audio? Only Gemini can."""
    return ready() and provider() == "gemini"


def audio_models() -> list:
    """The models that listen (PEAKCUT_AI_AUDIO_MODELS), else the usual ones. Empty when the service can't hear."""
    if not can_hear():
        return []
    return (_env_list("PEAKCUT_AI_AUDIO_MODELS") if _env_is_current() else []) or models()


def fix_models() -> list:
    """The models for small, simple jobs like proofreading captions (PEAKCUT_AI_FIX_MODELS), else the usual ones."""
    return (_env_list("PEAKCUT_AI_FIX_MODELS") if _env_is_current() else []) or models()


def fix_thinking() -> str:
    """How much a Gemini model thinks on those small jobs (PEAKCUT_AI_FIX_THINKING); nothing for other services."""
    return os.environ.get("PEAKCUT_AI_FIX_THINKING", "").strip() if provider() == "gemini" and _env_is_current() else ""


def timing_model() -> str:
    """Gemini's speech-to-text model that times each word in any language (PEAKCUT_AI_TIMING_MODEL), or ""."""
    return os.environ.get("PEAKCUT_AI_TIMING_MODEL", "").strip() if can_hear() and _env_is_current() else ""


def hear(model: str, prompt: str, audio: tuple, schema: dict, timeout: float | None = None, temperature: float = 0.4):
    """Ask a Gemini model about a stretch of sound (bytes, type): (answer, tokens sent, tokens written), or None
    when the service in use can't listen."""
    if not can_hear() or not audio:
        return None
    return _gemini(model, prompt, schema, timeout, temperature, audio=audio)


def word_times(audio: tuple, lang: str = "", timeout: float | None = None):
    """Each word said in this sound with its start and end, from Gemini's speech-to-text model: ([{"w", "s", "e"}],
    tokens sent, tokens written), or None when there is no such model in use."""
    model = timing_model()
    if not model or not audio:
        return None
    tc = {"mode": {"type": "verbatim", "timestamp_granularities": ["word"]}}
    if re.fullmatch(r"[a-z]{2,3}(-[A-Za-z]{2})?", lang or ""):
        tc["language_codes"] = [lang]
    body = {"model": "models/" + _gem(model), "generation_config": {"transcription_config": tc},
            "input": [{"type": "audio", "data": base64.b64encode(audio[0]).decode(), "mime_type": audio[1]}]}
    url = os.environ.get("PEAKCUT_AI_INTERACTIONS", "").strip() or base_url().rsplit("/models", 1)[0] + "/interactions"
    r = httpx.post(url, json=body, headers={"x-goog-api-key": key()},
                   timeout=config.AI_TIMEOUT if timeout is None else timeout)
    if r.status_code != 200:
        _fail(r, model)
    data = r.json()
    u = data.get("usage") or {}
    sent = int(u.get("total_input_tokens") or 0)
    wrote = int(u.get("total_output_tokens") or 0) + int(u.get("total_thought_tokens") or 0)
    num = lambda v: float(str(v or "0").rstrip("s") or 0)                                   # noqa: E731
    found = [{"w": re.sub(r"[\x00-\x1f\x7f]+", " ", str(a.get("text") or "")).strip()[:60],
              "s": round(num(a.get("start_offset")), 2), "e": round(num(a.get("end_offset")), 2)}
             for step in data.get("steps") or [] for part in step.get("content") or [] for a in part.get("annotations") or []
             if a.get("type") == "word_info" and str(a.get("text") or "").strip()]
    return found, sent, wrote


def see(prompt: str, image: bytes, timeout: float | None = None) -> tuple[str, int, int]:
    """Ask one model about one picture: (the answer as text, tokens in, tokens out).

    Nothing is broken by a service that cannot look at pictures, or a model that is only text: the answer
    comes back empty, or says something the caller does not understand, and the caller carries on without
    it. The picture is a JPEG, passed as base64 inside the ordinary message."""
    if not ready() or not image or not models():
        return "", 0, 0
    model = models()[0]
    b64 = base64.b64encode(image).decode()
    how = PROVIDERS[provider()][2]
    if how == "gemini":
        body = {"contents": [{"role": "user", "parts": [
            {"text": prompt},
            {"inline_data": {"mimeType": "image/jpeg", "data": b64}}]}]}
        wait = config.AI_TIMEOUT if timeout is None else timeout
        r = httpx.post(f"{base_url()}/{_gem(model)}:generateContent", json=body,
                       headers={"x-goog-api-key": key()}, timeout=wait)
        if r.status_code != 200:
            _fail(r, model)
        data = r.json()
        text = "".join(p.get("text", "") for p in data["candidates"][0]["content"]["parts"] if not p.get("thought"))
        u = data.get("usageMetadata", {})
        sent = int(u.get("promptTokenCount") or 0)
        return text, sent, max(0, int(u.get("totalTokenCount") or 0) - sent)
    if how == "anthropic":
        body = {"model": model, "max_tokens": 300, "messages": [{"role": "user", "content": [
            {"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": b64}},
            {"type": "text", "text": prompt}]}]}
        r = httpx.post(f"{base_url()}/messages", json=body, timeout=config.AI_TIMEOUT if timeout is None else timeout,
                       headers={"x-api-key": key(), "anthropic-version": "2023-06-01"})
        if r.status_code != 200:
            _fail(r, model)
        data = r.json()
        text = "".join(p.get("text", "") for p in data.get("content") or [] if p.get("type") == "text")
        u = data.get("usage") or {}
        return text, int(u.get("input_tokens") or 0), int(u.get("output_tokens") or 0)
    headers = {"Authorization": f"Bearer {key()}"} if key() else {}
    body = {"model": model, "stream": False, "messages": [{"role": "user", "content": [
        {"type": "text", "text": prompt},
        {"type": "image_url", "image_url": {"url": "data:image/jpeg;base64," + b64}}]}]}
    r = httpx.post(f"{base_url()}/chat/completions", json=body, headers=headers,
                   timeout=config.AI_TIMEOUT if timeout is None else timeout)
    if r.status_code != 200:
        _fail(r, model)
    data = _openai_body(r)
    text = (data["choices"][0]["message"].get("content") or "")
    u = data.get("usage") or {}
    return text, int(u.get("prompt_tokens") or 0), int(u.get("completion_tokens") or 0)


def _gem(model: str) -> str:
    """Gemini names models "models/gemini-2.5-flash"; the address already ends in /models, so only the bare id is used."""
    return model.removeprefix("models/")


def _media_parts(images=None, audio=None) -> list:
    """Pictures and sound as Gemini parts, in order, before the words."""
    parts = [{"inlineData": {"mimeType": typ, "data": base64.b64encode(raw).decode()}} for raw, typ in (images or [])]
    if audio:
        parts.append({"inlineData": {"mimeType": audio[1], "data": base64.b64encode(audio[0]).decode()}})
    return parts


def _gemini(model, prompt, schema, timeout=None, temperature=0.4, images=None, audio=None, thinking=""):
    url = f"{base_url()}/{_gem(model)}:generateContent"
    headers = {"x-goog-api-key": key()}
    media = _media_parts(images, audio)
    gen = {"temperature": temperature, "responseMimeType": "application/json", "responseSchema": schema}
    if thinking:                   # a number is a thinking budget (older models), a word a thinking level (newer ones)
        gen["thinkingConfig"] = {"thinkingBudget": int(thinking)} if str(thinking).isdigit() else {"thinkingLevel": str(thinking)}
    body = {"contents": [{"role": "user", "parts": media + [{"text": prompt}]}], "generationConfig": gen}
    deadline, budget = _budget(timeout)
    r = httpx.post(url, json=body, headers=headers, timeout=_remaining(deadline, budget))
    used_plain = False
    if r.status_code in (400, 422) and _param_refusal(
            r.text, ("responseschema", "response_schema", "responsemimetype", "response_mime_type", "thinkingconfig")):
        # Models like Gemma in the Gemini list support generateContent without responseSchema.
        plain = {"contents": [{"role": "user", "parts": media + [{"text": _wrapped(prompt, schema)}]}]}
        r = httpx.post(url, json=plain, headers=headers, timeout=_remaining(deadline, budget))
        used_plain = True
    if r.status_code != 200:
        _fail(r, model)
    data = r.json()
    u = data.get("usageMetadata", {})
    sent = int(u.get("promptTokenCount") or 0)
    wrote = max(0, int(u.get("totalTokenCount") or 0) - sent)    # the answer, and any thinking counted with it
    cand = (data.get("candidates") or [{}])[0] or {}
    finish = "length" if cand.get("finishReason") == "MAX_TOKENS" else cand.get("finishReason")
    try:
        # Thinking parts ({"thought": true, ...}) are not the JSON answer.
        text = "".join(p.get("text", "") for p in cand["content"]["parts"] if not p.get("thought"))
        if used_plain:
            return _parse_answer(text, finish, sent, wrote)
        parsed = json.loads(text)
    except (KeyError, IndexError, TypeError, ValueError) as e:
        why = "The AI ran out of output tokens before finishing its JSON." if finish == "length" else "The AI's answer could not be read."
        raise Unreadable(why, sent, wrote) from e
    return parsed, sent, wrote


def _openai_body(r):
    """The answer, whether the service sent plain JSON or an event stream.

    Some OpenAI-compatible servers answer with a stream of events unless the
    request says otherwise, so the answer is read from whichever shape arrived.
    A model that answers with a tool call instead of a message leaves the JSON in
    the call's arguments. A reasoning model that leaves content empty may put its
    answer in reasoning_content / reasoning instead."""
    try:
        data = r.json()
    except ValueError:
        data = _from_events(r.text)
    if not isinstance(data, dict):
        return {"choices": []}
    for ch in data.get("choices") or []:
        msg = ch.get("message") or {}
        if "content" in msg:
            msg["content"] = _text_of(msg.get("content"))
        if (msg.get("content") or "").strip():
            continue
        found = False
        for call in msg.get("tool_calls") or []:
            args = (call.get("function") or {}).get("arguments")
            if args:
                msg["content"] = args
                found = True
                break
        if not found:
            thought = _text_of(msg.get("reasoning_content")) or _text_of(msg.get("reasoning"))
            if thought:
                msg["content"] = thought
    return data


def _from_events(text: str) -> dict:
    """Read an answer out of a server-sent event stream."""
    parts, thoughts, usage, calls = [], [], {}, {}
    for line in (text or "").splitlines():
        line = line.strip()
        if not line.startswith("data:"):
            continue
        chunk = line[5:].strip()
        if not chunk or chunk == "[DONE]":
            continue
        try:
            d = json.loads(chunk)
        except ValueError:
            continue
        usage = d.get("usage") or usage
        for ch in d.get("choices") or []:
            for piece in ((ch.get("message") or {}), (ch.get("delta") or {})):
                if piece.get("content"):
                    parts.append(_text_of(piece["content"]))
                thought = _text_of(piece.get("reasoning_content")) or _text_of(piece.get("reasoning"))
                if thought:
                    thoughts.append(thought)
                for call in piece.get("tool_calls") or []:
                    i = call.get("index", 0)
                    calls[i] = calls.get(i, "") + ((call.get("function") or {}).get("arguments") or "")
    message = {"content": "".join(parts) or "".join(calls[i] for i in sorted(calls)) or "".join(thoughts)}
    return {"choices": [{"message": message}], "usage": usage}


def _openai(model, prompt, schema, timeout=None, temperature=0.4, images=None):
    headers = {"Authorization": f"Bearer {key()}"} if key() else {}
    content = _wrapped(prompt, schema)
    if images:
        content = [{"type": "text", "text": content}] + [
            {"type": "image_url", "image_url": {"url": f"data:{typ};base64," + base64.b64encode(raw).decode()}} for raw, typ in images]
    body = {"model": model, "messages": [{"role": "user", "content": content}], "stream": False}
    # Most services accept these two extras; a few models refuse one of them, so they are dropped on a refusal.
    # All attempts share one time budget, and a refusal about anything else (like context length) stops at once.
    extras = [{"temperature": temperature, "response_format": {"type": "json_object"}}, {"response_format": {"type": "json_object"}}, {}]
    deadline, budget = _budget(timeout)
    r = None
    for i, extra in enumerate(extras):
        r = httpx.post(f"{base_url()}/chat/completions", json={**body, **extra}, headers=headers,
                       timeout=_remaining(deadline, budget))
        if r.status_code not in (400, 422) or i == len(extras) - 1:
            break
        if not _param_refusal(r.text, ("temperature", "response_format", "responseformat")):
            break
    if r.status_code != 200:
        _fail(r, model)
    data = _openai_body(r)
    u = data.get("usage") or {}
    sent = int(u.get("prompt_tokens") or 0)
    wrote = int(u.get("completion_tokens") or 0)
    ch = (data.get("choices") or [{}])[0] or {}
    text = ((ch.get("message") or {}).get("content") or "")
    return _parse_answer(text, ch.get("finish_reason"), sent, wrote)


def _anthropic(model, prompt, schema, timeout=None, temperature=0.4, images=None):
    content = [{"type": "image", "source": {"type": "base64", "media_type": typ, "data": base64.b64encode(raw).decode()}}
               for raw, typ in (images or [])] + [{"type": "text", "text": _wrapped(prompt, schema)}]
    body = {"model": model, "max_tokens": 8192, "temperature": temperature, "messages": [{"role": "user", "content": content}]}
    r = httpx.post(f"{base_url()}/messages", json=body, timeout=config.AI_TIMEOUT if timeout is None else timeout,
                   headers={"x-api-key": key(), "anthropic-version": "2023-06-01"})
    if r.status_code != 200:
        _fail(r, model)
    data = r.json()
    text = "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")
    u = data.get("usage") or {}
    sent = int(u.get("input_tokens") or 0)
    wrote = int(u.get("output_tokens") or 0)
    finish = "length" if data.get("stop_reason") == "max_tokens" else data.get("stop_reason")
    return _parse_answer(text, finish, sent, wrote)
