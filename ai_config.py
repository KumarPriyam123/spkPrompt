"""AI answer settings: provider, model, API keys and the meeting context.

Stored in %APPDATA%\\SpeakerNotes\\settings.json, outside the project and the
exe folder, so the same settings work for `python overlay.py` and the packaged
SpeakerNotes.exe, survive rebuilds, and can never be committed to git or copied
into dist/. API keys are encrypted with Windows DPAPI (bound to the Windows user
account), so the file is useless if copied to another PC or account.

A key in .env (GEMINI_API_KEY / GROQ_API_KEY) is used only when no key has been
saved from the overlay's settings popup.
"""
import base64
import json
import os
import sys
import threading

PROVIDERS = {
    "gemini": {
        "label":    "Gemini",
        "base_url": "https://generativelanguage.googleapis.com/v1beta/openai",
        "model":    "gemini-3.5-flash",
        "env_key":  "GEMINI_API_KEY",
        "env_model": "GEMINI_MODEL",
        "key_hint": "aistudio.google.com → Get API key",
    },
    "groq": {
        "label":    "Groq",
        "base_url": "https://api.groq.com/openai/v1",
        "model":    "openai/gpt-oss-120b",
        "env_key":  "GROQ_API_KEY",
        "env_model": "GROQ_MODEL",
        "key_hint": "console.groq.com → API Keys",
    },
    "nvidia": {
        "label":    "NVIDIA",
        "base_url": "https://integrate.api.nvidia.com/v1",
        "model":    "nvidia/nemotron-3.5-lightning-30b-a3b",
        "env_key":  "NVIDIA_API_KEY",
        "env_model": "NVIDIA_MODEL",
        "key_hint": "build.nvidia.com → API Keys (nvapi-…)",
    },
}
DEFAULT_PROVIDER = "gemini"
MAX_CONTEXT_CHARS = 20000

_lock = threading.Lock()


# ── storage location ─────────────────────────────────────────────────────────

def settings_dir():
    base = os.environ.get("APPDATA")
    if base:
        return os.path.join(base, "SpeakerNotes")
    return os.path.join(os.path.expanduser("~"), ".speakernotes")


def settings_path():
    return os.path.join(settings_dir(), "settings.json")


# ── Windows DPAPI (CryptProtectData) via ctypes, no extra dependency ────────

def _dpapi(data, protect):
    import ctypes
    from ctypes import wintypes

    class BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD),
                    ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32, kernel32 = ctypes.windll.crypt32, ctypes.windll.kernel32
    buf = ctypes.create_string_buffer(data, len(data))
    blob_in = BLOB(len(data), ctypes.cast(buf, ctypes.POINTER(ctypes.c_char)))
    blob_out = BLOB()
    CRYPTPROTECT_UI_FORBIDDEN = 0x01
    fn = crypt32.CryptProtectData if protect else crypt32.CryptUnprotectData
    ok = fn(ctypes.byref(blob_in), None, None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out))
    if not ok:
        raise OSError(f"DPAPI failed (error {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def protect_secret(secret):
    raw = secret.encode("utf-8")
    if sys.platform == "win32":
        return "dpapi:" + base64.b64encode(_dpapi(raw, True)).decode("ascii")
    # Non-Windows (tests only): obfuscated, NOT encrypted.
    return "plain:" + base64.b64encode(raw).decode("ascii")


def unprotect_secret(stored):
    if not stored:
        return ""
    try:
        kind, _, payload = stored.partition(":")
        data = base64.b64decode(payload)
        if kind == "dpapi":
            return _dpapi(data, False).decode("utf-8")
        if kind == "plain":
            return data.decode("utf-8")
    except Exception as e:                    # noqa: BLE001 - other PC / account
        print(f"[AI] saved API key could not be decrypted ({type(e).__name__}); "
              f"enter it again in settings")
    return ""


# ── load / save ──────────────────────────────────────────────────────────────

def _read_all():
    try:
        with open(settings_path(), encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def _write_all(data):
    os.makedirs(settings_dir(), exist_ok=True)
    tmp = settings_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
    os.replace(tmp, settings_path())       # atomic: never a half-written file


def _ai_section(data):
    ai = data.get("ai")
    return ai if isinstance(ai, dict) else {}


def load():
    """Snapshot of the AI settings (keys decrypted, env fallbacks applied)."""
    with _lock:
        ai = _ai_section(_read_all())
    provider = ai.get("provider") if ai.get("provider") in PROVIDERS else DEFAULT_PROVIDER
    keys, models, key_source = {}, {}, {}
    for name, p in PROVIDERS.items():
        saved = unprotect_secret((ai.get("keys") or {}).get(name, ""))
        env = os.environ.get(p["env_key"], "").strip()
        keys[name] = saved or env
        key_source[name] = "saved" if saved else ("env" if env else "")
        models[name] = ((ai.get("models") or {}).get(name)
                        or os.environ.get(p["env_model"], "").strip()
                        or p["model"])
    return {
        "provider":   provider,
        "keys":       keys,
        "key_source": key_source,
        "models":     models,
        "context":    str(ai.get("context") or "")[:MAX_CONTEXT_CHARS],
        "auto":       bool(ai.get("auto", False)),
        "gap":        _clamp_gap(ai.get("gap", DEFAULT_GAP)),
    }


DEFAULT_GAP = 4.0


def _clamp_gap(v):
    try:
        return min(10.0, max(0.5, round(float(v) * 2) / 2))
    except (TypeError, ValueError):
        return DEFAULT_GAP


def save(provider=None, key=None, model=None, context=None, clear_key=False,
         auto=None, gap=None):
    """Update only the fields given. `key` applies to `provider` (or the
    current provider when provider is None)."""
    with _lock:
        data = _read_all()
        ai = _ai_section(data)
        if provider is not None and provider in PROVIDERS:
            ai["provider"] = provider
        target = ai.get("provider") if ai.get("provider") in PROVIDERS else DEFAULT_PROVIDER
        if key is not None and key.strip():
            ai.setdefault("keys", {})[target] = protect_secret(key.strip())
        if clear_key:
            (ai.get("keys") or {}).pop(target, None)
        if model is not None:
            m = model.strip()
            models = ai.setdefault("models", {})
            if m and m != PROVIDERS[target]["model"]:
                models[target] = m
            else:
                models.pop(target, None)
        if context is not None:
            ai["context"] = str(context)[:MAX_CONTEXT_CHARS]
        if auto is not None:
            ai["auto"] = bool(auto)
        if gap is not None:
            ai["gap"] = _clamp_gap(gap)
        data["ai"] = ai
        _write_all(data)


def active(settings=None):
    """(provider, base_url, model, key) for the selected provider."""
    s = settings or load()
    p = s["provider"]
    return p, PROVIDERS[p]["base_url"], s["models"][p], s["keys"][p]


def mask_key(key):
    if not key:
        return ""
    return ("•" * 6) + key[-4:] if len(key) > 8 else "•" * len(key)


def context_hash(text):
    """FNV-1a 32-bit over UTF-8 bytes, as hex. The phone UI computes the same
    hash in JS to show whether the laptop has its latest context."""
    h = 0x811C9DC5
    for b in (text or "").encode("utf-8"):
        h ^= b
        h = (h * 0x01000193) & 0xFFFFFFFF
    return f"{h:08x}"
