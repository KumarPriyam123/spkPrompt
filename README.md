# Speaker Notes

A floating speaker-notes overlay for Windows that is **completely invisible to screen capture** — Teams, Meet, Zoom, OBS, all of them. No admin rights. No drivers. No DLL injection. Just a Python window that hides itself using a single Win32 API call.

---

## Origin

This started with Netflix.

Like most streaming services, Netflix blocks screen recording — try to capture it and you get a black rectangle where the video should be. I got curious about how that worked. After digging into it, I found that Windows exposes a per-window flag called `SetWindowDisplayAffinity`. When you set it to `WDA_EXCLUDEFROMCAPTURE`, the window is rendered normally on your screen but the capture pipeline sees only a transparent void.

Netflix's player sets this flag on its video surface. That's the whole trick.

The obvious next thought: *what if I set that flag on a window I own?* A window full of presenter notes, floating over everything, visible only to me — invisible to whoever is watching my screen share.

That is exactly what this project is.

---

## What it does

- Displays your speaker notes as slide cards in a borderless, always-on-top window
- The window is **excluded from all screen capture** at the OS level — it simply does not exist as far as Teams, Meet, Zoom, or any recording software is concerned
- Notes sync live from your phone via Firebase or a local WebSocket — type on your phone, see it on your laptop instantly
- Three-card layout shows previous slide (faded), current slide (active), and next slide (preview) simultaneously
- Supports rich formatting: headings, subheadings, bullets, bold, and speaker-prompt callout boxes

---

## How the cloaking works

Windows has a display stack with multiple layers. Applications like Netflix render into a protected layer that the capture APIs cannot read. The mechanism is a single function:

```
SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
```

The critical constraint: **the calling process must own the window**. You cannot cloak someone else's window — Windows enforces this. This is why Netflix's protection cannot be trivially bypassed by an external tool, and it is also why self-cloaking works perfectly: our Python process creates its own tkinter window and immediately cloaks it.

There is one subtle gotcha: `tkinter.winfo_id()` returns an inner child HWND, not the top-level window handle. `SetWindowDisplayAffinity` rejects child windows with error 87 (invalid parameter). The fix is `GetParent(winfo_id())` to reach the real top-level HWND.

```python
inner = window.winfo_id()
hwnd  = ctypes.windll.user32.GetParent(inner) or inner
ctypes.windll.user32.SetWindowDisplayAffinity(hwnd, 0x00000011)
```

No admin. No elevated privileges. No side effects on the rest of the system.

---

## Features

- **Screen-capture invisible** — works against Teams, Meet, Zoom, OBS, Windows Game Bar, PrintScreen
- **Three-card viewport** — prev / active / next slide always visible; click to navigate
- **Live sync via Firebase** — type notes on your phone, updates appear on your laptop in under a second
- **Live sync via local WebSocket** — same-network mode with no internet dependency
- **Rich note formatting** — `#` headings, `##` subheadings, `**bold**`, `- bullets`, `> speaker prompts`
- **Speaker prompt boxes** — `>` lines render as a distinct highlighted callout box, separate from the main notes
- **Teleprompter mode** — auto-scroll with live word highlight, comfortable reading pace
- **Record laptop audio → transcript on your phone** — tap Record in the phone UI, tap again to stop; the text lands in the phone's clipboard
- **Live AI answers** — switch on from the phone; each client question gets a Gemini / Groq / NVIDIA Nemotron answer at the top of your notes
- **Slide switcher** — sidebar logs panel lists all slide titles; click to jump
- **Resize + drag** — 8-direction resize handles, drag from title bar
- **Opacity control** — adjustable from the settings popup
- **Meeting timer** — counts up from 00:00:00 on launch
- **Font size control** — A− / A+ buttons in the status bar
- **No admin, no DLL injection, no external drivers**

---

## Record laptop audio → transcript in your phone's clipboard

| Step | What happens |
|---|---|
| Tap **🎙 Record Audio** in the phone UI's Control Panel | The overlay captures what the laptop is *playing* (speakers / headphones, not the mic) and shows a blinking `● REC` badge |
| Tap **Stop & Copy** | The transcript is sent to the phone and copied to its clipboard |

- **Needs:** `pip install vosk pyaudiowpatch` (both are in `requirements.txt`, and `build_exe.ps1` bundles them into the exe).
- **Speech model:** downloaded automatically on first use (~40 MB, `vosk-model-small-en-us-0.15`) and unpacked next to `overlay.py` / the exe. Change it with `VOSK_MODEL_NAME` or `VOSK_MODEL` in `.env`.
- **Where the audio goes:** nowhere. Recognition runs on the laptop; only the finished text travels over your sync channel, and the phone deletes it from Firebase after copying.
- **If the browser blocks the automatic copy** (it must start during your tap), the transcript is shown with a Copy button instead.
- **Stop from the laptop:** click the `● REC` badge. Tapping Stop on the phone afterwards still fetches the text. A forgotten recording stops itself after 3 hours.
- **Accuracy:** Vosk's small model is fast and offline but rough: lowercase words, no real punctuation, weaker on accents and crosstalk.

---

## Live AI answers (phone switch → Gemini / Groq / NVIDIA)

When the client asks something, the answer appears at the **top of your normal notes card**, cloaked like the rest of the overlay and mirrored to the phone.

| Step | What happens |
|---|---|
| ⚙ → **AI ANSWERS** on the laptop | Pick Gemini, Groq or NVIDIA, paste the API key, **Test**, **Save** |
| 📝 **Context** in the phone's Control Panel | Before the meeting: who the client is, the role or deal, what to stress. Sent to the laptop |
| **✦ AI answers** switch on the phone | The laptop listens to the call audio and collects what the client says |
| **Manual** (default) / **Auto** switch + seconds slider | Manual: nothing is sent until you tap **Answer now**, then everything the client said since the last answer goes to the API. Auto: an answer starts once the client has paused for the slider's seconds (default 4 s) |
| Switch off | Listening stops and the transcript and answer are wiped from Firebase |

- **Only the client is answered.** It captures what the laptop *plays* (WASAPI loopback). The mic is never opened, so your own voice can't trigger it. Use headphones or speakers as the Windows default output.
- In Auto mode, one-to-two-word turns ("okay", "yeah") are ignored. If the AI decides a turn needs no reply, the previous answer stays on screen. A question split by a pause is merged.
- **Phone buttons:** ↻ Answer now (don't wait for the pause), ⌨ Ask (type a question), New chat (forget earlier Q/A), 📋 copy. The laptop's status bar has a **✦ AI** button too. The ↻ / ✕ on the panel re-answer / hide.
- **Key storage:** `%APPDATA%\SpeakerNotes\settings.json`, encrypted with Windows DPAPI (only your Windows account can read it). Same for `python overlay.py` and the exe, survives rebuilds, never in git or `dist/`. `GEMINI_API_KEY` / `GROQ_API_KEY` in `.env` are a fallback.
- **Models:** defaults are `gemini-3.5-flash`, `openai/gpt-oss-120b` (Groq) and `nvidia/nemotron-3.5-lightning-30b-a3b` (NVIDIA, free key at build.nvidia.com, ~40 requests/min). For better answers on NVIDIA try `nvidia/nemotron-3-super-120b-a12b`; thinking is switched off for Nemotron so it answers straight away. Model IDs change often: **Test** checks the key and lists what the key can use. For the shortest delay try `gemini-3.5-flash-lite`.
- **While AI is on, the answer fills the whole notes card** (notes and slide previews come back when AI is switched off). **✎ on the phone** edits the answer on the laptop as you type; the next answer replaces the edited text.
- **Overlay shows the answer only;** the phone shows question + answer. A gold box on the phone's answer marks the part the overlay is showing; drag the gold bar on the rail beside it (or ▲ ▼) to scroll the overlay from the phone. Scrolling the phone's own copy never moves the laptop.
- **Speed:** in Auto mode the answer starts the slider's seconds + the model's first-word time after the client stops; in Manual mode, the first-word time after you tap. Thinking is set to the lowest level (`minimal` on Gemini, `low` on Groq), the connection is opened when AI is switched on and kept alive, and an answer already streaming is not thrown away when the client adds a few words. The panel header shows `FIRST WORD IN x.xs` after each answer.
- **If it misbehaves:** `ai_debug.log` next to `overlay.py` / the exe records timings and errors for every turn (never the transcript). No reply for 12 s shows an error instead of hanging.
- **Speech-to-text** is Vosk (offline, the same model as Record Audio). It is rough on names and jargon; the prompt tells the model to infer.
- **What leaves the laptop:** the client's transcribed words + your context + your notes go to the API provider. While AI is on, the latest question/answer sits in `overlay/ai_state` in your Firebase DB (test-mode rules = readable by anyone with the URL). Context sent from the phone passes through `overlay/command` once.

## AI Copilot mode (100% on-device)

A built-in live interview copilot — like Parakeet, but nothing leaves your machine. Click the **✦ COPILOT** sidebar tab to arm it. It listens to the *other side's* audio (the call output, not your mic), transcribes it locally, and when you press **F9** it streams an AI-generated answer straight into the same cloaked card — invisible to the screen share.

- **Fully local** — system audio is captured via WASAPI loopback, transcribed on-device with faster-whisper, and answered by a local LLM running in [Ollama](https://ollama.com). The transcript and the answer never touch the network.
- **Manual trigger** — you decide when to answer (F9); nothing is sent automatically.
- **Your voice** — drop a short résumé summary in `copilot_profile.md` (git-ignored) and answers come back in first person, grounded in your background.

**Setup:** install [Ollama](https://ollama.com) and `ollama pull qwen3:8b`, then `pip install -r requirements.txt` (first run downloads the Whisper model). See `CLAUDE.md` for env overrides and GPU notes.

### Privacy & security notes

- **On-device guarantee:** the copilot only ever talks to `http://localhost:11434` (Ollama). No audio, transcript, or answer is uploaded anywhere. Model weights are downloaded once from Hugging Face and then run offline.
- **While copilot mode is active**, two system-level things happen, and stop the moment you leave the tab or close the app: (1) a **global F9 hotkey** is registered so the trigger works even when the meeting window is focused, and (2) **system output audio is captured** (loopback). Both are torn down on exit.
- The existing **Firebase / Local-WebSocket sync** (for notes) does send your *notes* off-machine by design — that is separate from the copilot, which is never routed into those sync paths. The Local WebSocket server is unauthenticated and LAN-exposed; use it on trusted networks.

---

## Web UI (phone_ui/index.html)

A single HTML file — no build step, no framework. Open it directly in your phone browser or deploy it to GitHub Pages / Vercel.

- Per-slide editor with syntax highlighting overlay
- Smart paste: copies from Word or Google Docs auto-convert to Markdown
- H1 / H2 / Bold / Bullet / Prompt toolbar buttons
- Dark and light theme
- Collapsible connection panel (collapses automatically after connecting)
- Firebase and Local WebSocket modes

---

## Requirements

- Windows 10 version 2004+ or Windows 11 (earlier builds lack `WDA_EXCLUDEFROMCAPTURE`)
- Python 3.9+
- `pywin32` (usually pre-installed or available via pip)

```powershell
pip install -r requirements.txt
```

---

## Setup

**1. Clone and create a virtual environment**
```powershell
git clone https://github.com/Sid009192/speaker-notes-prompter.git
cd speaker-notes-prompter
python -m venv .venv
.\.venv\Scripts\activate
pip install -r requirements.txt
```

**2. Configure your sync method**

Copy `.env.example` to `.env` and fill in your Firebase URL:
```
FIREBASE_URL=https://your-project-default-rtdb.firebaseio.com
```

Or leave it blank and use the `--firebase` / `--local` flags at runtime (see below).

---

## Running

```powershell
# Activate venv first
.\.venv\Scripts\activate

# Auto-connect using .env
python overlay.py

# Local text file
python overlay.py sample_notes.txt

# Firebase (URL overrides .env)
python overlay.py --firebase https://your-project-default-rtdb.firebaseio.com

# Local WebSocket (same network as phone)
python overlay.py --local
# Prints the LAN IP — enter it in the web UI

# Custom port
python overlay.py --local --port 9000
```

---

## Notes file format

```
# Slide Heading

## Subheading

Regular paragraph text. **Bold inline.**

- Bullet point one
- Bullet point two

> This is a speaker prompt — renders as a highlighted callout box.
> Visible only in the overlay, great for reminders and cues.

---

# Next Slide
```

`---` on its own line separates slides.

---

## Firebase setup (for live phone sync)

1. Go to [console.firebase.google.com](https://console.firebase.google.com) and create a project
2. Build → Realtime Database → Create Database → choose a region → **Start in test mode**
3. Copy the database URL (looks like `https://your-app-default-rtdb.firebaseio.com`)
4. Paste it into `.env` as `FIREBASE_URL=...` or enter it in the web UI

> Test mode rules expire after 30 days. Renew in Firebase Console → Rules if sync stops working.

---

## Project structure

```
overlay.py              # Main application — OverlayApp class
recorder.py             # Record Audio: WASAPI loopback capture -> Vosk transcript
live_answer.py          # AI answers: loopback -> Vosk -> client turn -> streamed Gemini/Groq answer
ai_config.py            # AI settings: provider, model, DPAPI-encrypted key, meeting context
copilot/                # Local, on-device AI copilot (capture, transcribe, LLM)
  capture.py            # WASAPI loopback audio capture
  transcriber.py        # faster-whisper STT (RealtimeSTT + Silero VAD)
  llm.py                # Ollama streaming client (local LLM)
  engine.py             # Orchestrator: audio -> STT -> buffer -> F9 -> answer
phone_ui/
  index.html            # Web UI for phone (no build step)
sample_notes.txt        # Example notes file
requirements.txt        # requests, websockets, + copilot deps
copilot_profile.example.md  # Template for your private résumé summary
.env.example            # Config template — copy to .env
```

---

## Keyboard shortcuts

| Key | Action |
|-----|--------|
| `←` / `→` | Previous / next slide |
| `Ctrl` + `Shift` + `` ` `` or `Ctrl` + `` ` `` | **Toggle show / hide overlay** (system-wide global hotkey + in-app) |
| `Ctrl` + `Shift` + `H` or `Ctrl` + `H` | **Toggle show / hide overlay** (alternative global hotkey) |
| `F2` or `Ctrl` + `E` | **Toggle Read-Only / Editable mode** (locks click-to-edit; enables content space drag) |
| `Alt` + `D` / `Alt` + `I` (or `Ctrl` + `[` / `]`) | **Decrease / increase window opacity** by 10% |
| `F9` | Copilot: answer the latest transcribed question (global while copilot mode is on) |
| `Ctrl` + `Shift` + `Q` | Screen capture: take screenshot of presenter's screen & sync to client |
| `Escape` | Close settings popup / slide switcher / stop copilot / exit |

---

## Limitations

- **Windows only** — `SetWindowDisplayAffinity` is a Win32 API with no equivalent on macOS or Linux
- **Requires Python** — not a standalone executable (though pyinstaller packaging is straightforward)
- Firebase test-mode rules are open read/write — suitable for personal use; add Firebase Auth for shared environments

---

## License

MIT

## Share a browser screen with the overlay

Connect both devices to the same Firebase database. In the web client, click **Share my screen**, choose a screen, window, or tab, and click **Start sharing**. The shared screen opens automatically in the Windows overlay. Drag across the preview to share a live snip. A yellow box always marks what the presenter sees, and everything outside it is dimmed. Click **Reset snip** to return to the full screen, window, or tab. A snip is sent at its own pixel size, so a small snip stays sharp on the overlay instead of being stretched.

When sharing starts, Chrome and Edge open a small always-on-top **floating view**. It shows the whole source with the yellow box, so you can see what is visible while you work in other tabs or apps. Drag inside it to move the box, or use **Full source** and **Stop**. If you share your whole display, keep the floating view outside the box. **Hide controls** reopens the floating view if you closed it. In browsers without it, **Floating view** shows the shared picture instead. When sharing a tab, Chrome's **Share this tab instead** button switches the share to the tab you are on. Return to **Manage screen share** to adjust the snip or stop sharing. The presenter can also end the share with **Stop viewing**.

The dialog shows what is being sent, for example `1920×1080 · 30 fps · 2.1 Mbps`, and says when the network or CPU is limiting quality. The overlay header shows the received size and frame rate. If the connection drops, the overlay keeps the last picture on screen and shows **Reconnecting…**. The share reconnects by itself.

On a scaled display (125%, 150%, 200%…), Windows enlarges the overlay, which would blur the shared screen. The overlay therefore draws the video in a separate window that is DPI-aware and sits exactly over the video area, so it shows at the screen's real resolution. Like the overlay, that window is excluded from screen capture; if Windows cannot exclude it, the overlay shows the video itself instead. Overlay menus or popups that open over the video switch back to the overlay's own view while they are open.

One live share is supported per Firebase database. Use a trusted Firebase room. Anyone with write access to its `overlay/screen_share` path can publish a share offer. Firebase carries connection details, and WebRTC carries the video. Deploy the full `phone_ui` web client, including the snip worker.

### Sharing across different networks

When the browser and the overlay are on different networks, a router or firewall can block a direct WebRTC connection. A TURN relay forwards the video when that happens. The video stays end-to-end encrypted through the relay.

1. In the Cloudflare dashboard, go to **Realtime > TURN Server** and create a TURN key. The first 1,000 GB each month are free, then it's $0.05 per GB.
2. In your Vercel project's **Environment Variables**, add `TURN_KEY_ID` and `TURN_KEY_API_TOKEN` from Cloudflare. Set `FIREBASE_URL` to the same database URL you use in the overlay. Only that room gets relay access.
3. Redeploy the Vercel project. There's nothing to set on the overlay's computer. The browser includes the relay credentials with the share, and they last 12 hours in the room.

For another TURN provider, keep `FIREBASE_URL` and use `TURN_URLS` (comma separated), `TURN_USERNAME`, and `TURN_PASSWORD` in Vercel in place of the two Cloudflare variables. To override the relay on the overlay's computer only, set `TURN_URL` (one URL), `TURN_USERNAME`, and `TURN_PASSWORD` in its `.env` file.
