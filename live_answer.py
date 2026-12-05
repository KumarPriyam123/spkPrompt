"""Live AI answers: client speech (system audio) -> Vosk -> turn -> LLM API.

Pipeline
  WASAPI loopback (what the PC PLAYS = the other side of the call; the mic is
  never opened, so your own voice can never trigger an answer)
  -> Vosk (offline, on the laptop) -> live partial + finalized words
  -> turn detection, two modes (set from the phone):
       manual: the client's words pile up until "Answer now" is pressed
       auto:   an answer starts once the client has been quiet for `gap` s
  -> streaming chat completion (Gemini or Groq, OpenAI-compatible endpoint,
     plain `requests` - no SDK, so PyInstaller needs nothing special)

Latency: the connection is opened before the first question (prewarm) and
kept alive, thinking is set to the provider's lowest level, and an answer in
flight is never thrown away because the client said a few more words - it
keeps streaming until a newer answer actually has text to show.

Every event is delivered through emit(event, **data) on worker threads; the
overlay marshals them onto the tk thread. Events:
  status  state, detail            loading | downloading(pct) | listening(device) | error
  heard   partial, pending         live words of the client turn in progress
  turn    turn, question           an answer for `question` is starting
  token   turn, question, text     answer text so far (cumulative, not a delta)
  done    turn, question, answer, skipped, ms   ms = turn end -> first word
  error   message, turn
  ready   error                    connection / key / model check after start

Timings and errors (never the transcript) are appended to ai_debug.log next
to the app.
"""
import json
import os
import queue
import re
import threading
import time

import recorder
from recorder import RecorderError, downmix_to_mono, download_model, find_model


def _env_float(name, default):
    try:
        return float(os.environ.get(name, "") or default)
    except ValueError:
        return default


TURN_GAP      = 4.0     # default auto-mode pause (s); the phone's slider sets it
MIN_GAP, MAX_GAP = 0.5, 10.0
MAX_PENDING_WORDS = 400  # manual mode keeps only the client's latest words
REPLY_TIMEOUT = _env_float("AI_REPLY_TIMEOUT", 12.0)  # s without a byte from the API = give up
CONNECT_TIMEOUT = 4.0
MIN_WORDS    = 3       # shorter turns ("okay", "yeah") are not answered
MERGE_WINDOW = 6.0     # s: a turn that follows an unfinished one is merged with it
MAX_INFLIGHT = 3       # answers allowed to run at once
WARM_IDLE    = 45.0    # s since the last API traffic before the connection is re-warmed
HISTORY      = 6       # previous Q/A pairs sent for continuity
SILENCE_FILL = 1.0     # s of silence fed to Vosk after audio stops
SKIP_TOKEN   = "[skip]"
MAX_NOTES    = 15000   # chars of meeting notes sent as context

# How to ask each provider for little or no thinking, fastest first; the next
# one is tried when the model rejects it (HTTP 400). Gemini 3.x Flash: "minimal"
# is effectively no thinking (~1 s to the first word), "low" can take seconds.
# NVIDIA Nemotron 3 / 3.5: thinking is on unless the chat template is told
# enable_thinking=false.
THINK_OFF = {
    "gemini": ({"reasoning_effort": "minimal"}, {"reasoning_effort": "low"}, {}),
    "groq":   ({"reasoning_effort": "low"}, {}),
    "nvidia": ({"chat_template_kwargs": {"enable_thinking": False}}, {}),
}
DEFAULT_THINK_OFF = ({"reasoning_effort": "low"}, {})
HEADER_TIMEOUT = 6.0    # s for the API to start replying on a REUSED connection;
                        # past that the connection is presumed dead and the
                        # request is sent again once on a fresh one

SYSTEM_PROMPT = """You are a live meeting assistant for the user, who reads your output on a private screen during a call. The other party's speech is captured from the call audio and transcribed automatically. Each time the other party finishes speaking, write what the user should say next.

Rules:
- Write in first person as the user, in natural spoken English that can be read aloud as is.
- Start with the direct answer in one or two sentences. Then at most three short bullet points starting with "- " for key specifics, numbers or examples. Stay under 90 words.
- Treat the meeting context and notes below as the source of truth about the user, their work and the topic. Never invent facts about the user; if the context lacks something, answer in general terms or suggest a short clarifying question.
- The transcript comes from speech recognition: lowercase, no punctuation, and some words may be misheard. Infer what was meant and answer that.
- Reply to every turn, including statements (acknowledge and add the most relevant point). Output exactly [skip] and nothing else only when the turn is pure filler: a greeting, "okay", "can you hear me", or unintelligible noise.
- No preamble, no headings, no markdown other than "- " bullets and **bold** for a key term."""

FORCE_NOTE = " (Reply to this now even if it looks unfinished or trivial. Do not output [skip].)"


def make_logger(app_dir):
    """log(msg): print + append to ai_debug.log (timings and errors only)."""
    path = os.path.join(app_dir, "ai_debug.log")
    lock = threading.Lock()
    try:
        if os.path.getsize(path) > 300_000:
            os.replace(path, path + ".old")
    except OSError:
        pass

    def log(msg):
        print("[AI] " + msg)
        now = time.time()
        line = f"{time.strftime('%Y-%m-%d %H:%M:%S', time.localtime(now))}.{int(now * 1000) % 1000:03d}  {msg}\n"
        try:
            with lock, open(path, "a", encoding="utf-8") as f:
                f.write(line)
        except OSError:
            pass
    return log


class LLMError(Exception):
    """A problem the user can act on (bad key, unknown model, quota...)."""


# ── LLM client (OpenAI-compatible chat completions, streamed) ────────────────

def _error_message(resp):
    try:
        body = resp.json()
        err = body[0] if isinstance(body, list) else body
        return str((err.get("error") or {}).get("message") or json.dumps(err)[:200])
    except Exception:                       # noqa: BLE001
        return (resp.text or "")[:200]


def _http_error(resp, model):
    msg = _error_message(resp)
    code = resp.status_code
    if code in (401, 403) or (code == 400 and "api key" in msg.lower()):
        return LLMError(f"API key rejected (HTTP {code}) - check it in ⚙ settings")
    if code == 404:
        return LLMError(f"Model '{model}' not found - fix it in ⚙ settings")
    if code == 429:
        return LLMError("Rate limit / quota reached (HTTP 429) - wait or switch provider")
    if code >= 500:
        return LLMError(f"The API is having trouble (HTTP {code}) - try again or switch provider")
    return LLMError(f"HTTP {code}: {msg}")


def _sse_lines(resp):
    """Lines of a streamed response the moment they arrive. iter_content /
    iter_lines buffer until the connection closes when the server does not use
    chunked encoding, which would turn a streamed answer into one late block."""
    raw = resp.raw
    read1 = getattr(raw, "read1", None)
    if read1 is None:                       # urllib3 < 2: byte-wise but unbuffered
        while True:
            line = raw.readline()
            if not line:
                return
            yield line
    buf = b""
    while True:
        data = read1(16384, decode_content=True)
        if not data:
            break
        buf += data
        while b"\n" in buf:
            line, buf = buf.split(b"\n", 1)
            yield line
    if buf:
        yield buf


_EFFORT_OK = {}     # (base_url, model) -> index of the thinking setting the endpoint accepted


def _think_label(extra):
    if extra.get("reasoning_effort"):
        return extra["reasoning_effort"]
    if "chat_template_kwargs" in extra:
        return "thinking off"
    return "default"


def _retune_read_timeout(resp, seconds):
    """After the first byte arrived on the short header timeout, give the rest
    of the stream the normal timeout. True when it worked."""
    finders = (
        lambda: resp.raw.connection.sock,          # keep-alive connection
        lambda: resp.raw._fp.fp.raw._sock,         # "Connection: close" reply: the
    )                                              # socket lives on in the reader only
    for find in finders:
        try:
            sock = find()
            if sock is not None:
                sock.settimeout(seconds)
                return True
        except Exception:                   # noqa: BLE001
            continue
    return False


_RETUNE_OK = [True]     # flips to False if this urllib3 cannot retune: no fast retry then


def _drop_pooled_connections(http):
    close = getattr(http, "close", None)    # requests.Session: closes idle pooled sockets;
    if close:                               # the session opens new ones on demand
        try:
            close()
        except Exception:                   # noqa: BLE001
            pass


class _ThinkFilter:
    """Hide a leading <think>...</think> block: some models put their
    reasoning in the answer text instead of a separate field."""
    OPEN, CLOSE = "<think>", "</think>"

    def __init__(self, on_text):
        self.on_text, self.buf, self.state = on_text, "", "start"   # start|inside|pass

    def __call__(self, text):
        if self.state == "after":           # drop the blank lines after </think>
            text = text.lstrip()
            if not text:
                return
            self.state = "pass"
        if self.state == "pass":
            self.on_text(text)
            return
        self.buf += text
        if self.state == "start":
            head = self.buf.lstrip()
            if self.OPEN.startswith(head) and len(head) < len(self.OPEN):
                return                      # could still become <think>
            if not head.startswith(self.OPEN):
                self.state, out, self.buf = "pass", self.buf, ""
                self.on_text(out)
                return
            self.state = "inside"
        end = self.buf.find(self.CLOSE)
        if end >= 0:
            rest = self.buf[end + len(self.CLOSE):].lstrip()
            self.state, self.buf = ("pass" if rest else "after"), ""
            if rest:
                self.on_text(rest)

    def strip(self, full):
        head = full.lstrip()
        if head.startswith(self.OPEN):
            end = head.find(self.CLOSE)
            return head[end + len(self.CLOSE):].lstrip() if end >= 0 else ""
        return full


def stream_chat(base_url, key, model, messages, on_text, should_stop=lambda: False,
                session=None, efforts=DEFAULT_THINK_OFF, on_complete=None, timing=None,
                fresh=False):
    """Stream a chat completion. on_text(delta) per content chunk; on_complete(text)
    the moment the model signals the end. Returns the full text. Raises LLMError.
    Stops early (returning what it has) when should_stop() turns true.
    `efforts`: extra request fields per thinking setting, tried in order.
    `fresh`: the connection was just opened, so no reason to suspect it."""
    import requests
    http = session or requests
    url = base_url.rstrip("/") + "/chat/completions"
    headers = {"Authorization": f"Bearer {key}", "Content-Type": "application/json",
               "Accept": "text/event-stream",
               "Accept-Encoding": "identity"}       # compression would batch the stream
    cache_key = (base_url, model)
    order = list(range(len(efforts)))
    if cache_key in _EFFORT_OK and _EFFORT_OK[cache_key] < len(efforts):
        order = [_EFFORT_OK[cache_key]]
    timing = timing if timing is not None else {}
    think = _ThinkFilter(on_text)
    done_cb = (lambda t: on_complete(think.strip(t))) if on_complete else None
    # Only a pooled (possibly dead) connection gets the short header timeout.
    fast = bool(session) and not fresh and _RETUNE_OK[0]
    pos = 0
    while pos < len(order):
        idx = order[pos]
        extra = efforts[idx]
        body = {"model": model, "messages": messages, "stream": True, **extra}
        timing["effort"] = _think_label(extra)
        payload = json.dumps(body).encode("utf-8")
        timing["bytes"] = len(payload)
        wait = HEADER_TIMEOUT if fast else REPLY_TIMEOUT
        try:
            resp = http.post(url, data=payload, headers=headers, stream=True,
                             timeout=(CONNECT_TIMEOUT, wait))
        except requests.ConnectTimeout as e:
            raise LLMError(f"Could not connect to the API in {CONNECT_TIMEOUT:.0f}s - "
                           f"network problem (try another network)") from e
        except (requests.Timeout, requests.ConnectionError) as e:
            if fast:                        # silently dropped keep-alive connection:
                fast = False                # resend once on a fresh one
                timing["retried"] = type(e).__name__
                _drop_pooled_connections(http)
                continue
            if isinstance(e, requests.Timeout):
                raise LLMError(f"No reply from the API in {REPLY_TIMEOUT:.0f}s - slow "
                               f"network or busy model. Press ↻ to retry") from e
            raise LLMError(f"Network error ({type(e).__name__}) - check the internet") from e
        except requests.RequestException as e:
            raise LLMError(f"Network error ({type(e).__name__}) - check the internet") from e
        with resp:
            if wait != REPLY_TIMEOUT and not _retune_read_timeout(resp, REPLY_TIMEOUT):
                _RETUNE_OK[0] = False       # keep the long timeout from now on
            if resp.status_code == 400:
                _EFFORT_OK.pop(cache_key, None)
                if extra and pos < len(order) - 1 and \
                        "api key" not in _error_message(resp).lower():
                    pos += 1                # this model rejects that thinking setting
                    continue
                if extra and len(order) == 1 and idx < len(efforts) - 1:
                    order = list(range(idx + 1, len(efforts)))   # cached setting went stale
                    pos = 0
                    continue
            if resp.status_code != 200:
                raise _http_error(resp, model)
            _EFFORT_OK[cache_key] = idx
            timing["headers"] = time.monotonic()
            return think.strip(_read_stream(resp, think, should_stop, done_cb))
    raise LLMError("The API rejected the request")       # not reached


def _read_stream(resp, on_text, should_stop, on_complete):
    import requests
    from urllib3.exceptions import HTTPError as Urllib3Error
    out, finished = [], False
    try:
        for line in _sse_lines(resp):
            if finished:
                continue        # read to the end so the connection is kept for the next turn
            if should_stop():
                break
            line = line.strip()
            if not line.startswith(b"data:"):
                continue
            data = line[5:].strip()
            if data == b"[DONE]":
                finished = True
                if on_complete:
                    on_complete("".join(out))
                continue
            try:
                msg = json.loads(data)
            except ValueError:
                continue
            if isinstance(msg, list):
                msg = msg[0] if msg else {}
            if not isinstance(msg, dict):
                continue
            if msg.get("error"):
                e = msg["error"]
                raise LLMError(e.get("message", str(e)) if isinstance(e, dict) else str(e))
            for ch in (msg.get("choices") or []):
                text = (ch.get("delta") or {}).get("content")
                if text:
                    out.append(text)
                    on_text(text)
    except (requests.RequestException, Urllib3Error, OSError) as e:
        if not out and not finished:
            if "timed out" in str(e).lower() or "timeout" in type(e).__name__.lower():
                raise LLMError(f"No reply from the API in {REPLY_TIMEOUT:.0f}s - slow network "
                               f"or busy model. Press ↻ to retry") from e
            raise LLMError(f"Connection dropped ({type(e).__name__})") from e
    return "".join(out)


def list_models(base_url, key, session=None, timeout=10):
    """Model ids the key can use (validates the key). Raises LLMError."""
    import requests
    try:
        r = (session or requests).get(base_url.rstrip("/") + "/models",
                                      headers={"Authorization": f"Bearer {key}"},
                                      timeout=(CONNECT_TIMEOUT, timeout))
    except requests.RequestException as e:
        raise LLMError(f"Network error ({type(e).__name__}) - check the internet") from e
    if r.status_code != 200:
        raise _http_error(r, "")
    ids = []
    try:
        for m in (r.json() or {}).get("data", []):
            mid = str(m.get("id", ""))
            ids.append(mid[7:] if mid.startswith("models/") else mid)
    except (ValueError, AttributeError):
        pass
    return ids


_V4_CHECKED = set()


def prefer_ipv4_if_v6_broken(host, port=443, timeout=1.5, log=None):
    """Some networks advertise IPv6 but drop it, or never answer IPv6 DNS
    lookups; every new connection then stalls for seconds before IPv4 is tried.
    Probe once per host and pin requests to IPv4 when IPv6 is slow or dead.
    Returns True when it switched."""
    import socket
    if host in _V4_CHECKED:
        return False
    _V4_CHECKED.add(host)
    log = log or (lambda m: None)

    def lookup(family):
        t0 = time.monotonic()
        try:
            res = socket.getaddrinfo(host, port, family, socket.SOCK_STREAM)
        except OSError:
            res = []
        return res, time.monotonic() - t0

    v4, t4 = lookup(socket.AF_INET)
    v6, t6 = lookup(socket.AF_INET6)
    log(f"dns {host}: {len(v4)} IPv4 in {t4 * 1000:.0f} ms, {len(v6)} IPv6 in {t6 * 1000:.0f} ms")
    if not v4:
        return False
    broken = t6 > timeout                   # the IPv6 lookup itself stalls
    if v6 and not broken:
        s = socket.socket(socket.AF_INET6, socket.SOCK_STREAM)
        s.settimeout(timeout)
        try:
            s.connect(v6[0][4])
        except OSError:
            broken = True
        finally:
            s.close()
    if broken:
        import urllib3.util.connection as uc
        uc.allowed_gai_family = lambda: socket.AF_INET
    return broken


IMG_RE = re.compile(r"!\[[^\]]*\]\([^)]*\)")


def build_messages(question, context, notes, history, force=False):
    sys_parts = [SYSTEM_PROMPT]
    if context.strip():
        sys_parts.append("## Meeting context (written by the user before the call)\n"
                         + context.strip())
    notes = IMG_RE.sub("", notes or "").strip()
    if notes:
        sys_parts.append("## The user's own notes for this meeting\n" + notes[:MAX_NOTES])
    msgs = [{"role": "system", "content": "\n\n".join(sys_parts)}]
    for q, a in history[-HISTORY:]:
        msgs.append({"role": "user", "content": f"The other party said: {q}"})
        msgs.append({"role": "assistant", "content": a})
    msgs.append({"role": "user", "content": f"The other party said: {question}"
                                            + (FORCE_NOTE if force else "")})
    return msgs


# ── engine ───────────────────────────────────────────────────────────────────

class LiveAnswerEngine:
    """get_config() -> (provider, base_url, model, key)
       get_context() -> (context_text, notes_text)"""

    def __init__(self, app_dir, get_config, get_context, emit, log=None):
        self.app_dir = app_dir
        self._get_config = get_config
        self._get_context = get_context
        self._emit_cb = emit
        self._log = log or (lambda msg: print("[AI] " + msg))
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._gen = 0                # bumped by stop/reset: everything in flight dies
        self._epoch = 0              # id of the newest turn
        self._lead = 0               # newest turn whose answer has text on screen
        self._live = {}              # turn id -> {"cancel": bool} for answers in flight
        self._latest = None          # (turn id, question, started) of the newest turn
        self._history = []           # [(question, answer)]
        self._last_question = ""
        self._carry = None           # (question, time) of a turn answered [skip]
        self._force_turn = threading.Event()
        self._drop_pending = threading.Event()
        self.auto = False            # False = answer only on answer_now()
        self.gap = TURN_GAP          # auto mode: s of client silence that ends a turn
        self._http = None
        self._last_net = 0.0         # monotonic time of the last API traffic
        self._warming = False

    # public API (any thread) ---------------------------------------------------

    @property
    def running(self):
        return bool(self._thread and self._thread.is_alive())

    def start(self):
        if self.running:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._listen, name="ai-listen", daemon=True)
        self._thread.start()
        self.prewarm(report=True)

    def stop(self):
        self._stop.set()
        with self._lock:
            self._gen += 1               # abort every stream in flight
            self._live.clear()
            self._latest = None

    def set_mode(self, auto, gap=None):
        self.auto = bool(auto)
        if gap is not None:
            self.gap = min(MAX_GAP, max(MIN_GAP, float(gap)))
        self._log(f"mode: {'auto after ' + format(self.gap, 'g') + 's pause' if self.auto else 'manual (Answer now)'}")

    def set_answer(self, question, text):
        """The user edited an answer: later questions see the edited version."""
        with self._lock:
            for i, (q, _a) in enumerate(self._history):
                if q == question:
                    self._history[i] = (q, text)

    def answer_now(self):
        """Answer the turn in progress right away; with nothing pending,
        re-answer the last question."""
        self._force_turn.set()

    def reset(self):
        self._drop_pending.set()         # forget words heard but not answered yet
        with self._lock:
            self._gen += 1
            self._live.clear()
            self._latest = None
            self._lead = self._epoch
            self._history = []
            self._last_question = ""
            self._carry = None

    def ask(self, question):
        """Answer a typed question (no audio needed)."""
        question = question.strip()
        if question:
            self._start_answer(question, merge=False, force=True)

    def prewarm(self, report=False):
        """Open (or refresh) the HTTPS connection to the provider in the
        background, so the next answer does not pay for DNS + TLS."""
        with self._lock:
            if self._warming:
                return
            self._warming = True
        threading.Thread(target=self._prewarm, args=(report,), name="ai-warm",
                         daemon=True).start()

    # internals -----------------------------------------------------------------

    def _session(self):
        if self._http is None:
            import requests
            self._http = requests.Session()
        return self._http

    def _prewarm(self, report):
        err, first_ms = "", 0
        try:
            provider, base_url, model, key = self._get_config()
            if not key:
                return
            from urllib.parse import urlparse
            host = urlparse(base_url).hostname or ""
            if report:
                try:
                    import urllib.request
                    px = urllib.request.getproxies()
                    self._log("system proxy: " + (", ".join(
                        f"{k} -> {urlparse(v).hostname or v}" for k, v in px.items()
                        if k in ("http", "https")) or "none"))
                except Exception:        # noqa: BLE001
                    pass
            if prefer_ipv4_if_v6_broken(host, log=self._log):
                self._log(f"IPv6 to {host} is slow or dead - using IPv4 only")
            t0 = time.monotonic()
            try:
                ids = list_models(base_url, key, session=self._session(), timeout=8)
            except LLMError as e:
                err = str(e)
                self._log(f"warm-up failed after {(time.monotonic() - t0) * 1000:.0f} ms: {err}")
                return
            self._last_net = time.monotonic()
            self._log(f"warm-up {(self._last_net - t0) * 1000:.0f} ms ({provider} / {model})")
            if ids and model not in ids:
                err = f"Model '{model}' is not offered for this key - fix it in ⚙ settings"
                return
            if report:
                # One tiny real question at switch-on: proves the model answers
                # (and how fast) before a client is waiting, and settles which
                # thinking level it accepts.
                t0, first, tm = time.monotonic(), [], {}
                try:
                    stream_chat(base_url, key, model,
                                [{"role": "user", "content": "Reply with the single word: ready"}],
                                lambda t: first.append(time.monotonic()),
                                should_stop=self._stop.is_set, session=self._session(),
                                efforts=THINK_OFF.get(provider, DEFAULT_THINK_OFF),
                                timing=tm, fresh=True)
                    self._last_net = time.monotonic()
                    first_ms = int(((first[0] if first else self._last_net) - t0) * 1000)
                    self._log(f"self-test ok: first word {first_ms} ms, done "
                              f"{(self._last_net - t0) * 1000:.0f} ms, effort={tm.get('effort')}")
                except LLMError as e:
                    err = f"Test question failed: {e}"
                    self._log(f"self-test FAILED after {(time.monotonic() - t0) * 1000:.0f} ms "
                              f"(effort={tm.get('effort')}): {e}")
        except Exception as e:           # noqa: BLE001 - warm-up must never break anything
            self._log(f"warm-up error: {type(e).__name__}: {e}")
        finally:
            self._warming = False
            if report and not self._stop.is_set():
                self._emit("ready", error=err, ms=first_ms)

    def _emit(self, event, **data):
        try:
            self._emit_cb(event, **data)
        except Exception as e:           # noqa: BLE001 - never kill a worker
            print(f"[AI] emit {event} failed: {type(e).__name__}: {e}")

    def _load_model(self):
        try:
            from vosk import Model, SetLogLevel
        except ImportError as e:
            raise RecorderError("Speech engine missing - run: pip install vosk") from e
        path = find_model(self.app_dir)
        if not path:
            self._emit("status", state="downloading", detail="0")
            path = download_model(self.app_dir,
                                  on_progress=lambda p: self._emit("status", state="downloading",
                                                                   detail=str(p)),
                                  cancelled=self._stop.is_set)
        SetLogLevel(-1)
        try:
            return Model(path)
        except Exception as e:           # noqa: BLE001
            raise RecorderError(f"Speech model at {path} could not be loaded") from e

    def _listen(self):
        try:
            self._listen_inner()
        except recorder._Cancelled:
            pass
        except RecorderError as e:
            self._log(f"listener stopped: {e}")
            self._emit("status", state="error", detail=str(e))
        except Exception as e:           # noqa: BLE001
            self._log(f"listener crashed: {type(e).__name__}: {e}")
            self._emit("status", state="error", detail=f"{type(e).__name__}: {e}")

    def _listen_inner(self):
        try:
            import pyaudiowpatch as pyaudio
        except ImportError as e:
            raise RecorderError("System-audio capture missing - run: "
                                "pip install pyaudiowpatch") from e
        self._emit("status", state="loading", detail="")
        model = self._load_model()
        from vosk import KaldiRecognizer
        if self._stop.is_set():
            return
        pa = pyaudio.PyAudio()
        stream = None
        chunks = queue.Queue()
        try:
            try:
                dev = pa.get_default_wasapi_loopback()
            except Exception as e:       # noqa: BLE001
                raise RecorderError("No speaker/headphone output found to listen to") from e
            rate = int(dev["defaultSampleRate"])
            channels = max(1, int(dev["maxInputChannels"]))

            def on_audio(in_data, frame_count, time_info, status):
                chunks.put(in_data)
                return (None, pyaudio.paContinue)

            try:
                stream = pa.open(format=pyaudio.paInt16, channels=channels, rate=rate,
                                 input=True, input_device_index=dev["index"],
                                 frames_per_buffer=max(256, rate // 10),
                                 stream_callback=on_audio)
            except Exception as e:       # noqa: BLE001
                raise RecorderError(f"Could not open the PC's audio output "
                                    f"({type(e).__name__})") from e
            rec = KaldiRecognizer(model, rate)
            self._log(f"listening on '{dev.get('name', '')}' {rate} Hz x{channels}, "
                      f"{'auto, ' + format(self.gap, 'g') + 's pause' if self.auto else 'manual'}")
            self._emit("status", state="listening", detail=str(dev.get("name", "")))
            self._recognize(rec, chunks, channels, rate)
        finally:
            try:
                if stream is not None:
                    stream.stop_stream()
                    stream.close()
            finally:
                pa.terminate()

    def _recognize(self, rec, chunks, channels, rate):
        """Feed audio to Vosk and cut client turns on pauses. Split from the
        capture code so tests can drive it with a fake recognizer."""
        pending, partial = [], ""
        self._drop_pending.clear()       # a reset from before listening started
        last_speech, last_heard_emit = 0.0, 0.0
        silence_fed, dirty = 0.0, False
        while not self._stop.is_set():
            try:
                data = chunks.get(timeout=0.1)
                silence_fed = 0.0
            except queue.Empty:
                data = None
                if silence_fed < SILENCE_FILL:
                    silence_fed += 0.2
                    data = b"\x00" * (2 * channels * (rate // 5))
            now = time.monotonic()
            changed = False
            if data:
                mono = downmix_to_mono(data, channels)
                if mono and rec.AcceptWaveform(mono):
                    t = json.loads(rec.Result()).get("text", "").strip()
                    if t:
                        pending.append(t)
                        last_speech = now
                    partial, changed = "", True
                else:
                    p = json.loads(rec.PartialResult()).get("partial", "").strip()
                    if p != partial:
                        if p and not partial and not pending and \
                                now - self._last_net > WARM_IDLE:
                            self.prewarm()       # client started talking: get the line hot
                        partial, changed = p, True
                        if p:
                            last_speech = now
            dirty = dirty or changed             # throttled, but the last update is never lost
            if dirty and now - last_heard_emit > 0.2:
                last_heard_emit, dirty = now, False
                self._emit("heard", partial=partial, pending=" ".join(pending))

            if self._drop_pending.is_set():
                self._drop_pending.clear()
                if partial:
                    rec.FinalResult()
                pending, partial, changed = [], "", True
                self._emit("heard", partial="", pending="")
            if len(pending) > 1 and sum(len(p.split()) for p in pending) > MAX_PENDING_WORDS:
                words = " ".join(pending).split()[-MAX_PENDING_WORDS:]
                pending = [" ".join(words)]
            forced = self._force_turn.is_set()
            if forced or (self.auto and (pending or partial) and now - last_speech >= self.gap):
                self._force_turn.clear()
                if partial:
                    t = json.loads(rec.FinalResult()).get("text", "").strip()
                    if t:
                        pending.append(t)
                    partial = ""
                text = " ".join(pending).strip()
                pending = []
                self._emit("heard", partial="", pending="")
                dirty = False
                if text and (forced or len(text.split()) >= MIN_WORDS):
                    self._start_answer(text, merge=True, force=forced)
                elif forced and self._last_question:
                    self._start_answer(self._last_question, merge=False, force=True)
                elif forced:
                    self._emit("error", message="Nothing to answer yet: wait for the client "
                                                "to speak, or type a question", turn=None)

    def _start_answer(self, question, merge, force=False):
        now = time.monotonic()
        with self._lock:
            lat = self._latest
            if merge and lat and lat[0] in self._live and now - lat[2] < MERGE_WINDOW:
                # the client kept talking while their previous turn was still
                # being answered: it was one question split by a pause
                question = f"{lat[1]} {question}"
            elif merge and self._carry and now - self._carry[1] < MERGE_WINDOW:
                # the previous fragment was judged filler ([skip]): join it
                question = f"{self._carry[0]} {question}"
            self._carry = None
            self._epoch += 1
            epoch, gen = self._epoch, self._gen
            # Answers already in flight keep running (see _answer); only when
            # too many pile up is the oldest one with nothing on screen dropped.
            waiting = sorted(e for e, s in self._live.items()
                             if not s["cancel"] and e != self._lead)
            running = sum(1 for s in self._live.values() if not s["cancel"])
            while running >= MAX_INFLIGHT and waiting:
                self._live[waiting.pop(0)]["cancel"] = True
                running -= 1
            slot = {"cancel": False}
            self._live[epoch] = slot
            self._latest = (epoch, question, now)
            self._last_question = question
        threading.Thread(target=self._answer, args=(epoch, gen, slot, question, force, now),
                         name="ai-answer", daemon=True).start()

    def _answer(self, epoch, gen, slot, question, force, t_turn):
        def alive():
            return (gen == self._gen and not self._stop.is_set()
                    and epoch >= self._lead and not slot["cancel"])

        ms = lambda t: (t - t_turn) * 1000                      # noqa: E731
        parts, state, timing = [], {"first": None, "finished": False}, {}
        words = len(question.split())

        def on_text(t):
            if not alive():
                return
            parts.append(t)
            so_far = "".join(parts).lstrip()
            # hold back output that could still turn out to be [skip]
            if SKIP_TOKEN.startswith(so_far[:len(SKIP_TOKEN)]) and len(so_far) <= len(SKIP_TOKEN):
                return
            if so_far.startswith(SKIP_TOKEN):
                if not force:
                    return
                so_far = so_far[len(SKIP_TOKEN):].lstrip()
                if not so_far:
                    return
            with self._lock:
                if epoch < self._lead or gen != self._gen:
                    return
                self._lead = epoch       # older answers still streaming stop here
            if state["first"] is None:
                state["first"] = time.monotonic()
            self._emit("token", turn=epoch, question=question, text=so_far)

        def finish(text):
            if state["finished"]:
                return
            state["finished"] = True
            answer = text.strip()
            if force and answer.startswith(SKIP_TOKEN):
                answer = answer[len(SKIP_TOKEN):].strip()
            skipped = answer.startswith(SKIP_TOKEN) or not answer
            now = time.monotonic()
            with self._lock:
                ok = alive()
                self._live.pop(epoch, None)
                if ok and skipped:
                    if self._latest and self._latest[0] == epoch:
                        self._carry = (question, now)
                elif ok:
                    self._lead = max(self._lead, epoch)
                    if self._history and question.startswith(self._history[-1][0]):
                        self._history.pop()          # the same question, now complete
                    self._history = (self._history + [(question, answer)])[-HISTORY:]
            first = state["first"] or now
            self._log(f"turn {epoch}: {words} words, effort={timing.get('effort')}"
                      + (f", resent on a fresh connection ({timing['retried']})"
                         if timing.get("retried") else "") + " | "
                      f"headers +{ms(timing.get('headers', now)):.0f} ms | "
                      f"first word +{ms(first):.0f} ms | done +{ms(now):.0f} ms | "
                      + ("skipped" if skipped else f"{len(answer)} chars")
                      + ("" if ok else " | superseded"))
            if ok:
                self._emit("done", turn=epoch, question=question,
                           answer="" if skipped else answer, skipped=skipped,
                           ms=int(ms(first)))

        try:
            self._emit("turn", turn=epoch, question=question)
            provider, base_url, model, key = self._get_config()
            if not key:
                raise LLMError("No API key - open ⚙ settings on the overlay and add one")
            context, notes = self._get_context()
            with self._lock:
                history = list(self._history)
            msgs = build_messages(question, context, notes, history, force)
            text = stream_chat(base_url, key, model, msgs, on_text,
                               should_stop=lambda: not alive(), session=self._session(),
                               efforts=THINK_OFF.get(provider, DEFAULT_THINK_OFF),
                               on_complete=finish, timing=timing)
            self._last_net = time.monotonic()
            finish(text)
        except Exception as e:           # noqa: BLE001 - LLMError or anything unexpected
            msg = str(e) if isinstance(e, LLMError) else f"{type(e).__name__}: {e}"
            self._log(f"turn {epoch}: {words} words, effort={timing.get('effort')}, "
                      f"{timing.get('bytes', 0)} byte request | FAILED "
                      f"+{ms(time.monotonic()):.0f} ms | {msg}")
            if gen == self._gen and not self._stop.is_set() and not slot["cancel"]:
                self._emit("error", message=msg, turn=epoch)
        finally:
            with self._lock:
                self._live.pop(epoch, None)
