"""System-audio recorder: WASAPI loopback -> Vosk -> transcript text.

Captures what the PC is PLAYING (speakers / headphones - the other side of a
call), never the microphone, and transcribes it offline with Vosk. Used by the
phone UI's Record button: rec_start begins a session, rec_stop returns the text.

Everything heavy is imported lazily so the overlay still starts when the
optional packages (pyaudiowpatch, vosk) are not installed.
"""
import array
import json
import os
import queue
import shutil
import threading
import time
import zipfile

# Small English model (~40 MB, Apache 2.0). Override in .env with
# VOSK_MODEL_NAME=vosk-model-small-en-in-0.4 (Indian English) or point
# VOSK_MODEL=<folder> at any unpacked Vosk model.
DEFAULT_MODEL_NAME = "vosk-model-small-en-us-0.15"
MODEL_BASE_URL     = "https://alphacephei.com/vosk/models/"
MAX_MODEL_ZIP      = 300 * 1024 * 1024   # refuse absurd downloads
MAX_SECONDS        = 3 * 60 * 60         # a forgotten recording stops itself
SILENCE_FILL       = 1.0                 # seconds of silence fed per audio gap


class RecorderError(Exception):
    """A problem the user can act on; the message is shown on the phone."""


class _Cancelled(Exception):
    pass


def downmix_to_mono(data, channels):
    """16-bit interleaved PCM -> mono (average of the first two channels)."""
    if channels <= 1:
        return data
    usable = len(data) - len(data) % (2 * channels)
    pcm = array.array("h")
    pcm.frombytes(data[:usable])
    left, right = pcm[0::channels], pcm[1::channels]
    return array.array("h", [(l + r) >> 1 for l, r in zip(left, right)]).tobytes()


def tidy(segments):
    """Vosk gives lowercase, unpunctuated utterances - one sentence per pause."""
    out = [s.strip() for s in segments if s and s.strip()]
    return " ".join(s[0].upper() + s[1:] + "." for s in out)


def model_name():
    return os.environ.get("VOSK_MODEL_NAME", "").strip() or DEFAULT_MODEL_NAME


def _is_model_dir(path):
    return os.path.isdir(os.path.join(path, "am")) or \
           os.path.isdir(os.path.join(path, "conf"))


def find_model(app_dir):
    """Return an unpacked Vosk model folder, or None."""
    wanted = model_name()
    cache = os.path.join(os.path.expanduser("~"), ".cache", "vosk")
    candidates = []
    env = os.environ.get("VOSK_MODEL", "").strip()
    if env:
        candidates.append(env)
    for base in (app_dir, cache):
        candidates.append(os.path.join(base, wanted))
    candidates.append(os.path.join(app_dir, "model"))
    for base in (app_dir, cache):
        try:
            for name in sorted(os.listdir(base)):
                if name.startswith("vosk-model"):
                    candidates.append(os.path.join(base, name))
        except OSError:
            pass
    for c in candidates:
        if os.path.isdir(c) and _is_model_dir(c):
            return c
    return None


def _model_inside(folder):
    """The model folder within an unpacked zip (the zip has one top folder)."""
    if _is_model_dir(folder):
        return folder
    try:
        for name in sorted(os.listdir(folder)):
            child = os.path.join(folder, name)
            if os.path.isdir(child) and _is_model_dir(child):
                return child
    except OSError:
        pass
    return None


def _safe_extract(zip_path, dest_dir):
    """Unzip, refusing entries that would land outside dest_dir (zip-slip)."""
    root = os.path.realpath(dest_dir)
    with zipfile.ZipFile(zip_path) as zf:
        for member in zf.namelist():
            target = os.path.realpath(os.path.join(root, member))
            if target != root and not target.startswith(root + os.sep):
                raise RecorderError("Speech model archive is malformed")
        zf.extractall(root)


def download_model(app_dir, on_progress=None, cancelled=None):
    """Fetch the model zip and unpack it next to the app (or in ~/.cache/vosk
    when the app folder is read-only). Returns the model folder."""
    import requests

    name = model_name()
    url = os.environ.get("VOSK_MODEL_URL", "").strip() or f"{MODEL_BASE_URL}{name}.zip"
    last_err = None
    for dest in (app_dir, os.path.join(os.path.expanduser("~"), ".cache", "vosk")):
        part = os.path.join(dest, name + ".zip.part")
        tmp  = os.path.join(dest, name + ".unpack")
        try:
            os.makedirs(dest, exist_ok=True)
            with requests.get(url, stream=True, timeout=(10, 30)) as r:
                if not r.ok:
                    raise RecorderError(
                        f"Speech model download failed (HTTP {r.status_code})")
                total = int(r.headers.get("content-length") or 0)
                if total > MAX_MODEL_ZIP:
                    raise RecorderError("Speech model download is too large")
                done, last_pct = 0, -1
                with open(part, "wb") as f:
                    for chunk in r.iter_content(256 * 1024):
                        if cancelled and cancelled():
                            raise _Cancelled()
                        f.write(chunk)
                        done += len(chunk)
                        if done > MAX_MODEL_ZIP:
                            raise RecorderError("Speech model download is too large")
                        pct = int(done * 100 / total) if total else 0
                        if on_progress and pct != last_pct and pct % 5 == 0:
                            last_pct = pct
                            on_progress(pct)
            # Unpack to a scratch folder and move into place in one step, so a
            # crash mid-unzip can never leave a half model that looks complete.
            shutil.rmtree(tmp, ignore_errors=True)
            _safe_extract(part, tmp)
            inner = _model_inside(tmp)
            if not inner:
                raise RecorderError("Downloaded speech model could not be unpacked")
            final = os.path.join(dest, name)
            if not os.path.isdir(final):
                os.replace(inner, final)
            return final
        except (RecorderError, _Cancelled):
            raise
        except OSError as e:               # read-only folder, disk full -> next dest
            last_err = e
        except Exception as e:             # noqa: BLE001 - network errors
            raise RecorderError(
                f"Speech model download failed - check the internet connection "
                f"({type(e).__name__})") from e
        finally:
            try:
                os.remove(part)
            except OSError:
                pass
            shutil.rmtree(tmp, ignore_errors=True)
    raise RecorderError(f"Could not save the speech model ({last_err})")


class _Session:
    def __init__(self):
        self.stop = threading.Event()
        self.done = threading.Event()
        self.text = ""
        self.error = ""
        self.recording = False


class SystemAudioRecorder:
    """One recording at a time. start() returns at once; the session reports
    progress through on_status(state, detail) from its own worker thread:
        "downloading" (detail = percent), "recording" (detail = device name),
        "error" (detail = message), "stopped".
    """

    def __init__(self, app_dir):
        self.app_dir = app_dir
        self._model = None
        self._model_path = None
        self._lock = threading.Lock()
        self._session = None

    @property
    def active(self):
        s = self._session
        return bool(s and not s.done.is_set())

    def start(self, on_status=None):
        """Begin a session. Returns False if one is already running."""
        with self._lock:
            if self.active:
                return False
            session = _Session()
            self._session = session
        threading.Thread(target=self._run, args=(session, on_status or (lambda *a: None)),
                         name="sysaudio-rec", daemon=True).start()
        return True

    def stop(self, timeout=8.0):
        """End the current (or last) session. Returns (text, error)."""
        session = self._session
        if session is None:
            return "", "Nothing was recorded"
        session.stop.set()
        if not session.done.wait(timeout):
            return "", "Recorder did not stop in time"
        return session.text, session.error

    def abort(self):
        """Signal the session to end without waiting (app is closing)."""
        session = self._session
        if session:
            session.stop.set()

    # ── worker ───────────────────────────────────────────────────────────────

    def _run(self, session, on_status):
        try:
            self._record(session, on_status)
        except _Cancelled:
            pass
        except RecorderError as e:
            session.error = str(e)
        except Exception as e:             # noqa: BLE001 - never kill the app
            session.error = f"{type(e).__name__}: {e}"
        finally:
            session.recording = False
            session.done.set()
            try:
                if session.error:
                    on_status("error", session.error)
                else:
                    on_status("stopped", "")
            except Exception:              # noqa: BLE001
                pass

    def _load_model(self, session, on_status):
        try:
            from vosk import Model, SetLogLevel
        except ImportError as e:
            raise RecorderError(
                "Speech engine missing on the PC - run: pip install vosk") from e
        path = find_model(self.app_dir)
        if not path:
            on_status("downloading", "0")
            path = download_model(self.app_dir,
                                  on_progress=lambda p: on_status("downloading", str(p)),
                                  cancelled=session.stop.is_set)
        if self._model is None or self._model_path != path:
            SetLogLevel(-1)                # silence Kaldi's stderr chatter
            try:
                self._model = Model(path)
            except Exception as e:         # noqa: BLE001
                raise RecorderError(f"Speech model at {path} could not be loaded") from e
            self._model_path = path
        return self._model

    @staticmethod
    def _loopback_device(pa):
        try:
            return pa.get_default_wasapi_loopback()
        except Exception as e:             # noqa: BLE001 - OSError / LookupError
            raise RecorderError(
                "No speaker/headphone output found to record on the PC") from e

    def _record(self, session, on_status):
        try:
            import pyaudiowpatch as pyaudio
        except ImportError as e:
            raise RecorderError(
                "System-audio capture missing on the PC - run: "
                "pip install pyaudiowpatch") from e
        model = self._load_model(session, on_status)
        from vosk import KaldiRecognizer   # _load_model already proved vosk imports
        if session.stop.is_set():
            raise _Cancelled()

        pa = pyaudio.PyAudio()
        stream = None
        chunks = queue.Queue()
        try:
            dev = self._loopback_device(pa)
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
            except Exception as e:         # noqa: BLE001
                raise RecorderError(
                    f"Could not open the PC's audio output for recording "
                    f"({type(e).__name__})") from e

            # Vosk resamples internally, so feed it the device's native rate.
            rec = KaldiRecognizer(model, rate)
            segments = []
            session.recording = True
            on_status("recording", str(dev.get("name", "")))

            started = time.monotonic()
            silence_fed = 0.0
            while not session.stop.is_set():
                if time.monotonic() - started > MAX_SECONDS:
                    break
                try:
                    data = chunks.get(timeout=0.2)
                    silence_fed = 0.0
                except queue.Empty:
                    # Loopback delivers nothing while the PC is silent. Feed a
                    # little silence so Vosk can close the sentence in progress.
                    if silence_fed >= SILENCE_FILL:
                        continue
                    silence_fed += 0.2
                    data = b"\x00" * (2 * channels * (rate // 5))
                self._feed(rec, data, channels, segments)

            session.recording = False
            try:
                stream.stop_stream()
            except Exception:              # noqa: BLE001
                pass
            while True:                    # audio that arrived before the stop
                try:
                    self._feed(rec, chunks.get_nowait(), channels, segments)
                except queue.Empty:
                    break
            segments.append(json.loads(rec.FinalResult()).get("text", ""))
            session.text = tidy(segments)
        finally:
            try:
                if stream is not None:
                    stream.close()
            finally:
                pa.terminate()

    @staticmethod
    def _feed(rec, data, channels, segments):
        mono = downmix_to_mono(data, channels)
        if mono and rec.AcceptWaveform(mono):
            segments.append(json.loads(rec.Result()).get("text", ""))

