import tkinter as tk
from tkinter import filedialog
import ctypes, re, sys, os, threading, json, time, asyncio
import queue
from copy import deepcopy

WDA_EXCLUDEFROMCAPTURE = 0x00000011


def _app_dir():
    """Directory to treat as 'next to overlay.py' — the real folder holding
    the .exe when frozen by PyInstaller (onefile extracts __file__ into a
    throwaway _MEIPASS temp dir, which is NOT where .env / vosk models live),
    otherwise the script's own folder for normal `python overlay.py` runs."""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.abspath(__file__))

# ── ALEXANDRIA COLOR TOKENS ──────────────────────────────────────────────────
C = {
    "bg":       "#141314",   # outer window bg
    "bar":      "#1b1c1d",   # top bar, sidebar
    "card_dim": "#191a1b",   # prev/next card background
    "card_act": "#1e2022",   # active card background
    "prompt":   "#252829",   # speaker prompt box bg
    "primary":  "#b1c5ff",   # accent bar, active icons, highlights
    "on_s":     "#e3e2e3",   # primary text
    "on_sv":    "#c3c6d5",   # secondary text
    "muted":    "#565966",   # prev/next preview text
    "outline":  "#434653",   # separators
    "tertiary": "#dcc661",   # archival gold
    "gold":     "#dcc661",   # alias for tertiary
    "red":      "#ff5f56",
    "yellow":   "#ffbd2e",
    "green":    "#27c93f",
}

MIN_W, MIN_H = 480, 360
SERIF = "Noto Serif"
SANS  = "Inter"
LABEL = "Public Sans"


class OverlayApp:

    # Default right-side hint in the copilot transcript pane (replaced by the live
    # partial words while editing the pending question).
    _COPILOT_TR_HINT = "click to edit  ·  Enter answer  ·  F10 new chat"

    def __init__(self, root):
        self.root      = root
        self.slides    = [""]                # blank body until notes load / sync
        self.current   = 0
        self.font_size = 12

        self._drag_x = self._drag_y = 0
        self._resize_data   = None
        self._sync_mode     = None
        self._sync_version  = 0          # increments to cancel old sync threads
        self._firebase_url  = ""         # last connected Firebase URL
        self._last_synced   = None       # last content seen/sent over sync (echo guard)
        self._edit_guard_until = 0       # ignore inbound sync briefly after a local edit
        self._fb_last_ok    = 0          # time of last Firebase stream activity
        self._fb_streams    = set()      # Firebase nodes whose push stream is connected
        self._http          = None       # keep-alive requests.Session for Firebase writes
        self._fb_put_lock    = threading.Lock()  # guards the single-writer slot below
        self._fb_put_pending = None      # newest content waiting to be PUT
        self._fb_put_busy    = False     # writer thread running
        self._remote_latest = None       # newest remote content (retried after a local edit)
        self._fb_presence_val = None     # last phone heartbeat value seen
        self._fb_presence_at  = 0        # local time that heartbeat last changed (peer-present)
        self._last_cmd_ts     = 0        # timestamp of the last processed remote command
        self._rec             = None     # SystemAudioRecorder, created on first use
        self._rec_req_id      = ""       # phone request id of the current / last recording
        self._rec_blink       = None     # after() id of the REC badge blink
        self._editing       = False      # active-card edit mode flag
        self._live_after    = None       # debounce id for live edit broadcasts
        self._ws_clients    = set()      # connected local-WS clients
        self._ws_loop       = None       # the asyncio loop running the WS server
        self._settings_win  = None
        self._logs_visible  = False
        self._logs_frame    = None
        self._elapsed       = 0
        self._live_state    = True

        self._imgs          = []         # live tk image refs for the active card (GC guard)
        self._img_store     = {}         # image token store: "1" -> data URL (prevents raw bytes in editor)
        self._img_cache     = {}         # decoded/resized tk images keyed by (src, size)
        self._readonly      = False      # read-only presenter mode (locks click-to-edit)
        self._hidden        = False      # overlay hidden via the global show/hide hotkey
        self._hotkey_id     = None       # id of the registered Win32 global hotkey
        self._hotkey_thread = None       # daemon thread running the hotkey message loop

        self._autoscroll_active   = False
        self._autoscroll_words    = []   # parallel: (start_idx, end_idx) tk positions
        self._word_texts          = []   # parallel: normalized word strings (voice match)
        self._autoscroll_word_idx = 0    # shared highlight pointer (auto + voice + seek)
        self._autoscroll_tick     = 0
        self._autoscroll_wpm      = 130  # teleprompter pace (words/min), slider-controlled
        self._autoscroll_after    = None # pending after() id, so speed changes apply live

        self._voice_active        = False
        self._voice_version       = 0    # increments to cancel old mic threads
        self._voice_spoken_count  = 0    # words consumed from the current partial

        # ── AI copilot (local, on-device) ──
        self._copilot           = None   # CopilotEngine instance (lazy)
        self._copilot_active    = False
        self._copilot_status    = "idle"
        self._copilot_transcript = []    # rolling transcript snapshot (list[str])
        self._copilot_question  = ""     # question currently being answered
        self._copilot_answer    = ""     # accumulated streamed answer
        self._copilot_hotkey    = False  # global F9 hook registered?
        self._copilot_hotkey_handle = None  # handle from keyboard.add_hotkey
        self._copilot_audio_rms = 0.0    # latest loopback RMS (audio-activity meter)
        self._copilot_audio_at  = 0.0    # monotonic time of last audio frame
        self._copilot_device    = ""     # captured device name (for diagnostics)
        self._copilot_last_heard = ""    # most recent transcript snippet (liveness)
        self._copilot_pane      = None   # live-transcript pane (built lazily)
        self._copilot_tr_text   = None   # the transcript tk.Text inside the pane
        self._copilot_tr_hint   = None   # right-side hint / live-words label in pane
        self._copilot_lines     = []     # finalized transcript lines (pane display)
        self._copilot_partial   = ""     # in-progress partial (live words)
        self._copilot_answer_epoch = 0   # generation id (drops stale aborted tokens)
        self._copilot_editing   = False  # editing the pending-question panel?
        self._copilot_think_open  = False  # THINKING section started this answer?
        self._copilot_answer_open = False  # ANSWER section started this answer?

        # ── Live AI answers (client audio -> Gemini/Groq; toggled from the phone) ──
        self._ai_engine     = None       # live_answer.LiveAnswerEngine while ON
        self._ai_on         = False
        self._ai_state      = "off"      # off|loading|downloading|listening|thinking|answering
        self._ai_detail     = ""         # device name / download % / provider info
        self._ai_error      = ""         # last error, shown until the next answer
        self._ai_listen_err = ""         # why the audio listener stopped (needs off/on)
        self._ai_question   = ""         # client turn being / last answered
        self._ai_answer     = ""         # answer text so far
        self._ai_pending_q  = ""         # question being answered (shown once tokens arrive)
        self._ai_heard      = ""         # live words of the client turn in progress
        self._ai_turn       = 0          # newest engine turn id
        self._ai_shown      = 0          # turn id whose answer is on screen
        self._ai_note       = ""         # "0.9s" / "no reply needed" after a turn
        self._ai_speaking   = False      # client words arriving right now
        self._ai_view       = (0.0, 1.0) # visible part of the answer panel (yview)
        self._ai_view_turn  = -1         # answer whose scroll position is kept
        self._ai_full       = False      # AI answer owns the whole notes card
        self._ai_edit_turn  = -1         # answer the phone has edited (streaming can't overwrite it)
        self._ai_think_t0   = 0.0        # when the current THINKING started
        self._ai_log_fn     = None       # live_answer.make_logger(), created on first use
        self._ai_paint_after = None      # throttled panel repaint
        self._ai_cfg_cache  = None       # ai_config.load() snapshot
        self._ai_pub_lock    = threading.Lock()
        self._ai_pub_pending = None      # newest ai_state payload waiting to be sent
        self._ai_pub_busy    = False

        self._user32 = ctypes.WinDLL("user32", use_last_error=True)

        self._quitting = False
        self._share = None
        self._share_panel = None
        self._share_view = None
        self._share_photo = None
        self._share_poll = None
        self._share_events = queue.SimpleQueue()
        self._seen_share_ids = set()
        self._dismissed_sessions = set()
        self._setup_window()
        self._build_ui()
        self._cloak(self.root)
        self._setup_resize_handles()
        self.render_slide()
        self._tick_timer()
        self.root.focus_force()
        self._register_global_hotkey()
        self.root.after(15000, self._ai_heartbeat)

    # ── WINDOW ───────────────────────────────────────────────────────────────

    def _setup_window(self):
        self.root.title("AsusServiceOLED")
        self.root.overrideredirect(True)
        self.root.attributes("-topmost", True)
        self.root.attributes("-alpha", 0.93)
        self.root.geometry("700x500+150+100")
        self.root.configure(bg=C["bg"])
        self.root.minsize(MIN_W, MIN_H)
        self._apply_stealth_style(self.root)

    def _apply_stealth_style(self, window=None):
        """Ensure the window has WS_EX_TOOLWINDOW and no WS_EX_APPWINDOW
        so it never appears on the taskbar, in the tray, or in Alt+Tab,
        and Windows Task Manager classifies it under Background Processes."""
        if window is None:
            window = self.root
        try:
            window.update_idletasks()
            inner = window.winfo_id()
            hwnd  = ctypes.windll.user32.GetParent(inner) or inner
            GWL_EXSTYLE = -20
            WS_EX_TOOLWINDOW = 0x00000080
            WS_EX_APPWINDOW  = 0x00040000
            style = self._user32.GetWindowLongW(hwnd, GWL_EXSTYLE)
            style = (style | WS_EX_TOOLWINDOW) & ~WS_EX_APPWINDOW
            self._user32.SetWindowLongW(hwnd, GWL_EXSTYLE, style)
            self._user32.SetWindowPos(hwnd, 0, 0, 0, 0, 0, 0x0027)
        except Exception:
            pass

    def _cloak(self, window):
        window.update()
        self._apply_stealth_style(window)
        inner = window.winfo_id()
        hwnd  = ctypes.windll.user32.GetParent(inner) or inner
        ret   = self._user32.SetWindowDisplayAffinity(hwnd, WDA_EXCLUDEFROMCAPTURE)
        if window is self.root:
            self._capture_excluded = bool(ret)
        if ret == 0:
            err = ctypes.get_last_error()
            print(f"WARNING: screen-capture cloaking failed "
                  f"(HWND={hwnd:#x}, error={err}). "
                  "The overlay may be visible in screen shares.")

    def _quit(self):
        """Tear down background workers (copilot engine + global F9 hook + STT
        child processes) before destroying the window, so nothing is orphaned."""
        if getattr(self, "_quitting", False):
            return                       # idempotent — ignore a second close event
        self._quitting = True
        self._sync_version += 1
        self._close_screen_share()
        if self._rec is not None:
            self._rec.abort()            # release the audio device; don't wait
        if self._ai_engine is not None:
            self._ai_engine.stop()       # release the loopback device, stop any answer
        try:
            if self._copilot_active:
                self._stop_copilot(set_notes_tab=False)
        except Exception as e:           # noqa: BLE001 — never let cleanup block close
            print(f"[Copilot] teardown error on quit: {type(e).__name__}: {e}")
        finally:
            try:
                self.root.destroy()
            except tk.TclError:
                pass                     # already destroyed

    def _minimize(self):
        """Collapse or expand the overlay smoothly without ever touching the taskbar."""
        if getattr(self, "_collapsed", False):
            self._collapsed = False
            h = getattr(self, "_saved_height", 500)
            self.root.minsize(MIN_W, MIN_H)
            if hasattr(self, "_body"):
                self._body.pack(fill="both", expand=True)
            self.root.geometry(f"{self.root.winfo_width()}x{h}+{self.root.winfo_x()}+{self.root.winfo_y()}")
        else:
            self._collapsed = True
            self._saved_height = max(self.root.winfo_height(), MIN_H)
            if hasattr(self, "_body"):
                self._body.pack_forget()
            self.root.minsize(MIN_W, 44)
            self.root.geometry(f"{self.root.winfo_width()}x44+{self.root.winfo_x()}+{self.root.winfo_y()}")
        self._cloak(self.root)

    # ── UI BUILD ─────────────────────────────────────────────────────────────

    def _build_ui(self):
        self._build_topbar()
        self._build_body()
        self._bind_keys()

    # ── TOP BAR ──────────────────────────────────────────────────────────────

    def _build_topbar(self):
        bar = tk.Frame(self.root, bg=C["bar"], height=44)
        bar.pack(fill="x", side="top")
        bar.pack_propagate(False)
        bar.bind("<ButtonPress-1>", self._start_drag)
        bar.bind("<B1-Motion>",     self._do_drag)

        left = tk.Frame(bar, bg=C["bar"])
        left.pack(side="left", padx=(14, 0))
        left.bind("<ButtonPress-1>", self._start_drag)
        left.bind("<B1-Motion>",     self._do_drag)

        # Muted window controls — same grey as separators, so they don't pull
        # the eye away from the notes.
        for symbol, cmd in [
            ("✕", self._quit),
            ("−", self._minimize),
            ("●", self._minimize),
        ]:
            dot = tk.Frame(left, bg=C["outline"], width=16, height=16,
                           cursor="hand2")
            dot.pack(side="left", padx=3)
            dot.pack_propagate(False)
            lbl = tk.Label(dot, text=symbol, bg=C["outline"], fg=C["on_sv"],
                           font=(SANS, 8, "bold"), cursor="hand2")
            lbl.place(relx=0.5, rely=0.5, anchor="center")
            for w in (dot, lbl):
                w.bind("<Button-1>", lambda e, c=cmd: c())

        tk.Label(left, text="  📖", bg=C["bar"], fg=C["primary"],
                 font=(SANS, 13)).pack(side="left", padx=(8, 4))

        title = tk.Label(left, text="PRESENTER PRO — ALEXANDRIA",
                         bg=C["bar"], fg=C["on_sv"], font=(LABEL, 8, "bold"))
        title.pack(side="left")
        title.bind("<ButtonPress-1>", self._start_drag)
        title.bind("<B1-Motion>",     self._do_drag)

        # Read-only indicator: just "R", packed only while read-only (click = exit)
        self._ro_badge = tk.Label(left, text="R", bg=C["gold"], fg=C["bar"],
                                  font=(LABEL, 8, "bold"), padx=5, cursor="hand2")
        self._ro_badge.bind("<Button-1>", lambda e: self._toggle_readonly())

        # System-audio recording indicator (phone "Record" button): packed only
        # while recording. Click it to stop from the laptop.
        self._rec_badge = tk.Label(left, text="● REC", bg=C["bar"], fg=C["red"],
                                   font=(LABEL, 8, "bold"), padx=5, cursor="hand2")
        self._rec_badge.bind("<Button-1>", lambda e: self._rec_stop_local())

        # Right cluster
        right = tk.Frame(bar, bg=C["bar"])
        right.pack(side="right", padx=(0, 14))

        self._gear_btn = tk.Button(
            right, text="⚙", bg=C["bar"], fg=C["on_sv"],
            bd=0, font=(SANS, 13), cursor="hand2",
            activebackground=C["bar"], activeforeground=C["primary"],
            relief="flat", command=self._open_settings)
        self._gear_btn.pack(side="right", padx=(6, 0))

        # ── QUICK VISIBILITY / OPACITY SLIDER ──
        op_f = tk.Frame(right, bg=C["bar"])
        op_f.pack(side="right", padx=(6, 10))
        tk.Label(op_f, text="👁", bg=C["bar"], fg=C["on_sv"],
                 font=(SANS, 10)).pack(side="left", padx=(0, 2))
        curr_alpha = int(round(self.root.attributes("-alpha") * 100)) if self.root.attributes("-alpha") else 95
        self._top_op_label = tk.Label(op_f, text=f"{curr_alpha}%", bg=C["bar"],
                                      fg=C["on_sv"], font=(LABEL, 8, "bold"),
                                      width=4, anchor="w")
        self._top_op_label.pack(side="left")
        self._top_op_scale = tk.Scale(
            op_f, from_=0, to=100, orient="horizontal",
            showvalue=False, length=64, width=12, sliderlength=14,
            bg=C["bar"], troughcolor=C["card_act"], highlightthickness=0,
            bd=0, sliderrelief="flat", activebackground=C["primary"],
            cursor="hand2", command=self._on_opacity)
        self._top_op_scale.set(curr_alpha)
        self._top_op_scale.pack(side="left", padx=(2, 0))

        tk.Frame(right, bg=C["outline"], width=1).pack(
            side="right", fill="y", pady=10, padx=8)

        self.timer_label = tk.Label(right, text="00:00:00",
                                    bg=C["bar"], fg=C["on_sv"],
                                    font=(LABEL, 9))
        self.timer_label.pack(side="right", padx=(0, 4))

        tk.Label(right, text="🕐", bg=C["bar"], fg=C["on_sv"],
                 font=(SANS, 10)).pack(side="right")

        self._live_frame = tk.Frame(right, bg=C["bar"])
        self._live_dot   = tk.Label(self._live_frame, text="●",
                                    fg=C["primary"], bg=C["bar"],
                                    font=(SANS, 7))
        self._live_dot.pack(side="left")
        self._live_label = tk.Label(self._live_frame, text="LIVE SYNCING",
                                    bg=C["bar"], fg=C["primary"],
                                    font=(LABEL, 7, "bold"))
        self._live_label.pack(side="left", padx=(3, 0))

    # ── BODY ─────────────────────────────────────────────────────────────────

    def _on_fb_share(self, value, version, poll=None):
        from screen_receiver import share_record

        # The stream mutates its local mirror on the next patch. Neither the
        # stream nor the fallback GET thread may call Tk (including after).
        if value is None or share_record(value):
            self._share_events.put((deepcopy(value), version, poll))

    def _drain_share_events(self, version):
        if self._quitting or self._sync_version != version:
            return
        while not self._share_events.empty():
            value, source, poll = self._share_events.get_nowait()
            if poll is None or poll is self._share_poll:
                self._apply_screen_share(value, source)
        self.root.after(50, self._drain_share_events, version)

    def _poll_screen_share(self, url, version, stop):
        """A network change can leave the push stream silently stalled for 75 s."""
        import requests

        with requests.Session() as session:
            while not stop.is_set():
                started = time.monotonic()
                try:
                    response = session.get(url, timeout=1.5)
                    response.raise_for_status()
                    if not stop.is_set():
                        self._on_fb_share(response.json(), version, stop)
                except requests.RequestException:
                    pass
                stop.wait(max(0, 1.5 - (time.monotonic() - started)))

    def _stop_share_receiver(self):
        if self._share_poll:
            self._share_poll.set()
            self._share_poll = None
        if self._share:
            self._share.close()
            self._share = None

    def _close_screen_share(self):
        self._stop_share_receiver()
        if self._share_view:
            self._share_view.destroy()
            self._share_view = None
        if self._share_panel:
            self._share_panel.destroy()
            self._share_panel = None
            self._share_photo = None

    def _dismiss_screen_share(self):
        receiver = self._share
        self._dismissed_sessions.add(receiver.session)
        self._close_screen_share()
        threading.Thread(target=receiver.dismiss, name="screen-dismiss", daemon=True).start()

    def _apply_screen_share(self, share, version):
        if self._sync_version != version or self._quitting:
            return
        if share is None or not self._capture_excluded:
            self._close_screen_share()
            return
        from screen_receiver import ScreenReceiver, active_share

        session = share.get("session", share["id"])
        if self._share and self._share.session != session:
            self._close_screen_share()
        if self._share and self._share.id == share["id"]:
            # The peer decides whether expiry matters. An old snapshot or our
            # own error echo must not tear down a live or reconnecting panel.
            self._share.expires = max(self._share.expires, share["expires"])
            return
        if share["id"] in self._seen_share_ids or share.get("answer") or not active_share(share):
            return
        self._seen_share_ids.add(share["id"])
        receiver = ScreenReceiver(self._firebase_url, share)
        if session in self._dismissed_sessions:
            threading.Thread(target=receiver.dismiss, name="screen-dismiss", daemon=True).start()
            return
        self._stop_share_receiver()
        self._share = receiver
        if self._share_panel is None:
            self._open_share_panel(version)
        threading.Thread(target=receiver.run, name="screen-receiver", daemon=True).start()

    def _open_share_panel(self, version):
        from PIL import ImageTk

        panel = self._share_panel = tk.Frame(self._body, bg="black")
        panel.place(relwidth=1, relheight=1)
        header = tk.Frame(panel, bg=C["bar"])
        header.pack(fill="x")
        tk.Label(header, text="Shared screen", bg=C["bar"], fg=C["on_s"]).pack(side="left", padx=10)

        tk.Button(header, text="Stop viewing", command=self._dismiss_screen_share).pack(side="right")
        info = tk.Label(header, text="", bg=C["bar"], fg=C["on_sv"], font=(LABEL, 7))
        info.pack(side="right", padx=8)
        # No border or padding: the receiver scales each frame to exactly this area.
        image = tk.Label(panel, bg="black", fg="white", text="Connecting to the shared screen…",
                         bd=0, padx=0, pady=0, highlightthickness=0)
        image.pack(fill="both", expand=True)
        # On a scaled display Windows enlarges this whole window, halving the
        # video's resolution at 200%. A capture-excluded DPI-aware popup kept
        # over the video area shows it at the screen's real resolution instead.
        view = None
        try:
            from crisp_view import CrispView
            owner = ctypes.windll.user32.GetParent(self.root.winfo_id()) or self.root.winfo_id()
            view = CrispView.create(owner)
            if view and view.scale() < 1.05:     # Windows is not scaling the overlay
                view.destroy()
                view = None
        except Exception as exc:  # noqa: BLE001 - the Tk view below still works
            print(f"[Screen share] Sharp view unavailable: {type(exc).__name__}: {exc}")
            view = None
        self._share_view = view
        frame = None
        shown = None
        info_at = 0.0
        first_id = self._share.id
        lost_at = None

        def covered():
            """Something of the overlay's own (a menu, a popup) is over the video.
            Samples stay clear of the edges, where the resize grips sit. Other
            apps' windows (None here) stack above the popup anyway."""
            x, y = image.winfo_rootx(), image.winfo_rooty()
            w, h = image.winfo_width(), image.winfo_height()
            hits = (image.winfo_containing(x + w * fx // 4, y + h * fy // 4)
                    for fx, fy in ((2, 2), (1, 1), (3, 1), (1, 3), (3, 3)))
            return any(hit is not None and hit is not image for hit in hits)

        def paint():
            nonlocal frame, shown, info_at, lost_at
            if self._share_panel is not panel:
                return
            receiver = self._share
            now = time.monotonic()
            if (self._sync_version != version or self._quitting or not self._capture_excluded
                    or (receiver.done and not receiver.error)):
                self._close_screen_share()
                return
            if receiver.done:
                if not self._share_poll:
                    lost_at = now
                    self._share_poll = threading.Event()
                    threading.Thread(target=self._poll_screen_share,
                                     args=(receiver.url, version, self._share_poll),
                                     name="screen-poll", daemon=True).start()
                elif now - lost_at >= 60:
                    self._close_screen_share()
                    return

            # Keep the last rendered frame (including its sharp copy) across
            # attempts, even when the new offer beats our own loss detection.
            frame = receiver.frame or frame
            receiver.want_bgrx = view is not None
            width, height = image.winfo_width(), image.winfo_height()
            visible = image.winfo_viewable() and width > 1 and height > 1
            # Until the first frame, the label's "Connecting…" text stays visible.
            sharp = view is not None and visible and frame is not None and not covered()
            if sharp:
                view.place(image.winfo_rootx(), image.winfo_rooty(), width, height,
                           float(self.root.attributes("-alpha")))
                receiver.set_target(*view.size)
            else:
                if view:
                    view.hide()
                if visible:
                    receiver.set_target(width, height)
            if frame and (frame[0], sharp) != shown and visible:
                # Frames arrive already scaled to the video area, off the UI thread.
                if sharp:
                    view.show(*frame[1].size, frame[2])
                else:
                    # Pasting into the same Tk image is cheaper than making a new one.
                    bitmap = frame[1]
                    photo = self._share_photo
                    if photo is not None and (photo.width(), photo.height()) == bitmap.size:
                        photo.paste(bitmap)
                    else:
                        self._share_photo = ImageTk.PhotoImage(bitmap)
                        image.configure(image=self._share_photo, text="")
                shown = (frame[0], sharp)
            if receiver.done or (receiver.id != first_id and not receiver.frame):
                label = info if frame else image
                if label.cget("text") != "Reconnecting…":
                    label.configure(text="Reconnecting…")
                info_at = 0.0
            elif receiver.source_size and now - info_at >= 0.5:
                info_at = now
                width, height = receiver.source_size
                text = f"{width}×{height} · {receiver.fps:.0f} fps"
                if info.cget("text") != text:
                    info.configure(text=text)
            self.root.after(15, paint)

        paint()

    def _build_body(self):
        self._body = tk.Frame(self.root, bg=C["bg"])
        self._body.pack(fill="both", expand=True)
        self._build_sidebar(self._body)
        self._build_main_column(self._body)

    # ── SIDEBAR ──────────────────────────────────────────────────────────────

    def _build_sidebar(self, parent):
        sb = tk.Frame(parent, bg=C["bar"], width=72)
        sb.pack(side="left", fill="y")
        sb.pack_propagate(False)
        self._sidebar = sb

        self._active_tab  = "notes"
        self._tab_widgets = {}

        def make_tab(icon, label, name, cmd):
            a    = (name == "notes")
            ibg  = C["primary"] if a else C["bar"]
            ifg  = C["bar"]     if a else C["on_sv"]
            nfg  = C["primary"] if a else C["on_sv"]
            wrap = tk.Frame(sb, bg=C["bar"], cursor="hand2")
            wrap.pack(pady=(14, 0))
            icon_f = tk.Frame(wrap, bg=ibg, width=38, height=38)
            icon_f.pack(); icon_f.pack_propagate(False)
            icon_l = tk.Label(icon_f, text=icon, bg=ibg, fg=ifg, font=(SANS, 15))
            icon_l.pack(expand=True)
            name_l = tk.Label(wrap, text=label, bg=C["bar"], fg=nfg,
                              font=(LABEL, 7, "bold"))
            name_l.pack(pady=(2, 0))
            self._tab_widgets[name] = (icon_f, icon_l, name_l)

            def click(e, n=name, c=cmd):
                self._set_active_tab(n); c()

            for w in (wrap, icon_f, icon_l, name_l):
                w.bind("<Button-1>", click)

        make_tab("✏", "NOTES",   "notes",   self._show_notes)
        make_tab("≡", "LOGS",    "logs",    self._toggle_logs_panel)
        make_tab("✦", "COPILOT", "copilot", self._toggle_copilot)

        hf = tk.Frame(sb, bg=C["bar"], cursor="hand2")
        hf.pack(side="bottom", pady=12)
        tk.Label(hf, text="?", bg=C["bar"], fg=C["on_sv"],
                 font=(LABEL, 12, "bold")).pack()

    def _set_active_tab(self, name):
        # Leaving the copilot tab tears the pipeline down (without re-grabbing
        # the tab we're in the middle of switching to).
        if name != "copilot" and self._copilot_active:
            self._stop_copilot(set_notes_tab=False)
        self._active_tab = name
        for n, (icon_f, icon_l, name_l) in self._tab_widgets.items():
            a = (n == name)
            ibg = C["primary"] if a else C["bar"]
            icon_f.config(bg=ibg)
            icon_l.config(bg=ibg, fg=C["bar"] if a else C["on_sv"])
            name_l.config(fg=C["primary"] if a else C["on_sv"])

    def _show_notes(self):
        if self._logs_visible:
            self._hide_logs()

    # ── MAIN COLUMN ──────────────────────────────────────────────────────────

    def _build_main_column(self, parent):
        col = tk.Frame(parent, bg=C["bg"])
        col.pack(side="left", fill="both", expand=True)
        self._main_col = col
        self._build_statusbar(col)
        self._build_viewport(col)
        self._build_progress(col)

    # ── STATUS BAR ───────────────────────────────────────────────────────────

    def _build_statusbar(self, parent):
        bar = tk.Frame(parent, bg=C["bar"], height=40)
        bar.pack(fill="x")
        bar.pack_propagate(False)
        self._statusbar = bar

        self._breadcrumb = tk.Label(bar, text="",
                                    bg=C["bar"], fg=C["outline"],
                                    font=(LABEL, 8, "bold"))
        self._breadcrumb.pack(side="left", padx=(16, 0))

        right = tk.Frame(bar, bg=C["bar"])
        right.pack(side="right", padx=8)

        _b = dict(bg=C["card_act"], fg=C["on_s"], bd=0,
                  font=(LABEL, 8, "bold"), width=3, cursor="hand2",
                  relief="flat", activebackground=C["primary"],
                  activeforeground=C["bg"], padx=5, pady=4)

        tk.Button(right, text="A−",
                  command=lambda: self._change_font(-1), **_b).pack(
                  side="left", padx=(0, 2))
        tk.Button(right, text="A+",
                  command=lambda: self._change_font(1),  **_b).pack(
                  side="left", padx=(0, 8))

        self._readonly_btn = tk.Button(
            right, text="EDITABLE", command=self._toggle_readonly,
            bg="#252829", fg="#ffffff", bd=1, relief="solid",
            font=(SANS, 8, "bold"), cursor="hand2",
            activebackground=C["primary"], activeforeground=C["bg"],
            padx=10, pady=4)
        self._readonly_btn.pack(side="left", padx=(0, 8))

        self._auto_btn = tk.Button(
            right, text="▶  AUTO", command=self._toggle_autoscroll,
            bg=C["on_s"], fg=C["bg"], bd=0, font=(LABEL, 8, "bold"),
            cursor="hand2", relief="flat",
            activebackground=C["primary"], activeforeground=C["bg"],
            padx=10, pady=4)
        self._auto_btn.pack(side="left")

        self._voice_btn = tk.Button(
            right, text="🎤  SYNC", command=self._toggle_voice,
            bg=C["on_s"], fg=C["bg"], bd=0, font=(LABEL, 8, "bold"),
            cursor="hand2", relief="flat",
            activebackground=C["primary"], activeforeground=C["bg"],
            padx=10, pady=4)
        self._voice_btn.pack(side="left", padx=(6, 0))

        # Live AI answers on/off (also toggled from the phone's Control Panel)
        self._ai_btn = tk.Button(
            right, text="✦  AI", command=lambda: self._ai_set(not self._ai_on),
            bg=C["card_act"], fg=C["on_sv"], bd=0, font=(LABEL, 8, "bold"),
            cursor="hand2", relief="flat",
            activebackground=C["gold"], activeforeground=C["bg"],
            padx=10, pady=4)
        self._ai_btn.pack(side="left", padx=(6, 0))

        # Auto-scroll speed (words per minute)
        tk.Label(right, text="SPEED", bg=C["bar"], fg=C["muted"],
                 font=(LABEL, 7, "bold")).pack(side="left", padx=(12, 4))
        self._speed_scale = tk.Scale(
            right, from_=60, to=320, orient="horizontal",
            showvalue=False, length=80, width=14, sliderlength=18,
            bg=C["bar"], troughcolor=C["card_act"], highlightthickness=0,
            bd=0, sliderrelief="raised", activebackground=C["primary"],
            cursor="hand2", command=self._on_speed_change)
        self._speed_scale.set(self._autoscroll_wpm)
        self._speed_scale.pack(side="left")
        self._speed_label = tk.Label(right, text=str(self._autoscroll_wpm),
                                     bg=C["bar"], fg=C["on_sv"],
                                     font=(LABEL, 8, "bold"), width=3, anchor="w")
        self._speed_label.pack(side="left", padx=(4, 0))

    # ── VIEWPORT — three distinct card boxes ─────────────────────────────────
    #
    # Layout uses grid so we can show/hide prev & next cards cleanly.
    # row 0 = prev card   (hidden on first slide)
    # row 1 = active card (always visible, expands to fill space)
    # row 2 = next card   (hidden on last slide)

    def _build_viewport(self, parent):
        vp = tk.Frame(parent, bg=C["bg"])
        vp.pack(fill="both", expand=True, padx=8, pady=(6, 0))
        vp.grid_rowconfigure(1, weight=1)
        vp.grid_columnconfigure(0, weight=1)
        self._vp = vp

        # ── PREV CARD ──
        pc = tk.Frame(vp, bg=C["card_dim"], cursor="hand2")
        pc.grid(row=0, column=0, sticky="ew", pady=(0, 4))
        self._prev_card = pc

        self._prev_nav  = tk.Label(pc, text="", bg=C["card_dim"],
                                   fg=C["outline"], font=(LABEL, 7, "bold"),
                                   anchor="w", cursor="hand2")
        self._prev_nav.pack(fill="x", padx=14, pady=(8, 2))

        self._prev_text = tk.Label(pc, text="", bg=C["card_dim"],
                                   fg=C["muted"],
                                   font=(SERIF, self.font_size - 2, "italic"),
                                   anchor="w", justify="left",
                                   wraplength=1,   # set dynamically
                                   cursor="hand2")
        self._prev_text.pack(fill="x", padx=14, pady=(0, 8))

        for w in (pc, self._prev_nav, self._prev_text):
            w.bind("<Button-1>", lambda e: self.navigate(-1))
            w.bind("<Enter>",    lambda e: self._prev_card.config(bg=C["card_act"]))
            w.bind("<Leave>",    lambda e: self._prev_card.config(bg=C["card_dim"]))

        # ── ACTIVE CARD ──
        ac_outer = tk.Frame(vp, bg=C["card_act"])
        ac_outer.grid(row=1, column=0, sticky="nsew", pady=(0, 4))
        ac_outer.grid_rowconfigure(0, weight=1)
        ac_outer.grid_columnconfigure(1, weight=1)
        self._active_card = ac_outer

        # left blue accent bar
        accent = tk.Frame(ac_outer, bg=C["primary"], width=3)
        accent.grid(row=0, column=0, sticky="ns")

        # inner content frame
        inner = tk.Frame(ac_outer, bg=C["card_act"])
        inner.grid(row=0, column=1, sticky="nsew")
        inner.grid_rowconfigure(2, weight=1)     # row 1 = AI answer panel, row 2 = notes
        inner.grid_columnconfigure(0, weight=1)
        self._card_inner = inner

        self._manuscript_lbl = tk.Label(
            inner, text="", bg=C["card_act"],
            fg=C["primary"], font=(LABEL, 8, "bold"), anchor="w")
        self._manuscript_lbl.grid(row=0, column=0, sticky="ew",
                                  padx=(14, 10), pady=(10, 4))

        self.text = tk.Text(
            inner,
            bg=C["card_act"], fg=C["on_s"],
            relief="flat", bd=0, state="disabled",
            wrap="word", cursor="arrow",
            font=(SANS, self.font_size),
            padx=14, pady=4,
            spacing2=4, spacing3=4,
            selectbackground=C["outline"],
            insertwidth=0)
        self.text.grid(row=2, column=0, sticky="nsew")
        self._ai_build_panel(inner)
        self.text.bind("<Button-1>", self._on_text_click)
        self.text.bind("<B1-Motion>", self._on_text_motion)

        # Content area drag handlers for read mode
        for w in (vp, ac_outer, accent, inner, self._manuscript_lbl, self._body, self._main_col):
            w.bind("<ButtonPress-1>", self._on_content_drag_start)
            w.bind("<B1-Motion>",     self._on_content_drag_motion)

        self._configure_tags()

        # ── NEXT CARD ──
        nc = tk.Frame(vp, bg=C["card_dim"], cursor="hand2")
        nc.grid(row=2, column=0, sticky="ew")
        self._next_card = nc

        # dashed separator line
        sep = tk.Frame(nc, bg=C["outline"], height=1)
        sep.pack(fill="x")

        self._next_nav  = tk.Label(nc, text="", bg=C["card_dim"],
                                   fg=C["outline"], font=(LABEL, 7, "bold"),
                                   anchor="w", cursor="hand2")
        self._next_nav.pack(fill="x", padx=14, pady=(8, 2))

        self._next_text = tk.Label(nc, text="", bg=C["card_dim"],
                                   fg=C["muted"],
                                   font=(SANS, self.font_size - 2),
                                   anchor="w", justify="left",
                                   wraplength=1,
                                   cursor="hand2")
        self._next_text.pack(fill="x", padx=14, pady=(0, 8))

        for w in (nc, self._next_nav, self._next_text, sep):
            w.bind("<Button-1>", lambda e: self.navigate(1))
            w.bind("<Enter>",    lambda e: self._next_card.config(bg=C["card_act"]))
            w.bind("<Leave>",    lambda e: self._next_card.config(bg=C["card_dim"]))

        # keep wraplength in sync with window width
        vp.bind("<Configure>", self._on_vp_resize)

    def _on_vp_resize(self, event):
        wl = max(100, event.width - 56)
        self._prev_text.config(wraplength=wl)
        self._next_text.config(wraplength=wl)

    # ── PROGRESS BAR ─────────────────────────────────────────────────────────

    def _build_progress(self, parent):
        prog = tk.Frame(parent, bg=C["bar"], height=2)
        prog.pack(fill="x")
        prog.pack_propagate(False)
        self._prog_fill = tk.Frame(prog, bg=C["primary"])
        self._prog_fill.place(x=0, y=0, relheight=1, width=0)

    def _update_progress(self):
        total = len(self.slides)
        ratio = 1.0 if total <= 1 else self.current / (total - 1)
        self.root.update_idletasks()
        w = self._prog_fill.master.winfo_width()
        self._prog_fill.place(x=0, y=0, relheight=1, width=max(1, int(w * ratio)))

    # ── TEXT TAGS ────────────────────────────────────────────────────────────

    def _configure_tags(self):
        fs = self.font_size
        t  = self.text
        t.tag_configure("h1",
            font=(SERIF, fs + 10, "bold"), foreground=C["on_s"],
            spacing1=6, spacing3=4)
        t.tag_configure("h2",
            font=(SERIF, fs + 4,  "bold"), foreground=C["on_s"],
            spacing1=4, spacing3=3)
        t.tag_configure("body",
            font=(SANS, fs), foreground=C["on_s"], spacing1=2)
        t.tag_configure("bold",
            font=(SANS, fs, "bold"), foreground=C["on_s"])
        t.tag_configure("bullet",
            font=(SANS, fs), foreground=C["on_s"],
            lmargin1=24, lmargin2=24, spacing1=2)
        t.tag_configure("prompt_header",
            font=(LABEL, fs - 2, "bold"), foreground=C["primary"],
            spacing1=14, spacing3=4)
        t.tag_configure("prompt_body",
            font=(SERIF, fs, "italic"), foreground=C["on_sv"],
            lmargin1=14, lmargin2=14, rmargin=14,
            background=C["prompt"], spacing1=4, spacing3=8)
        t.tag_configure("keyword",
            font=(SANS, fs), foreground=C["primary"],
            background="#1e2a40", underline=True)
        t.tag_configure("autoscroll_hl",
            background=C["primary"], foreground=C["bg"])
        t.tag_configure("copilot_think",        # the model's live reasoning preview
            font=(SERIF, fs - 1, "italic"), foreground=C["muted"],
            lmargin1=12, lmargin2=12, rmargin=12, spacing1=1)

    # ── SLIDE RENDERING ──────────────────────────────────────────────────────

    def _extract_title(self, slide):
        for line in slide.split('\n'):
            s = line.strip()
            if s.startswith('# '):  return s[2:]
            if s.startswith('## '): return s[3:]
        return None

    def _preview_text(self, slide, max_lines=2):
        """Return plain-text preview (strips markdown, max N lines)."""
        out = []
        for line in slide.split('\n'):
            s = line.strip()
            if not s:
                continue
            for prefix in ('## ', '# ', '- ', '* ', '> '):
                if s.startswith(prefix):
                    s = s[len(prefix):]
                    break
            # Collapse ![alt](...) images to a marker so base64 never bloats previews
            s = re.sub(r'!\[[^\]]*\]\([^)]*\)', '🖼 image', s)
            # Strip **bold**
            s = re.sub(r'\*\*(.+?)\*\*', r'\1', s)
            # Strip ==highlight==
            s = re.sub(r'==(.+?)==', r'\1', s)
            if s:
                out.append(s)
            if len(out) >= max_lines:
                break
        return '  '.join(out)

    def _insert_rich(self, line, base_tag):
        """Insert one line with **bold** and ==keyword== parsing."""
        parts = re.split(r'==(.+?)==', line)
        for ki, kp in enumerate(parts):
            if ki % 2 == 1:
                self.text.insert("end", kp, "keyword")
            else:
                for bi, bp in enumerate(re.split(r'\*\*', kp)):
                    if bp:
                        self.text.insert("end", bp,
                                         "bold" if bi % 2 == 1 else base_tag)
        self.text.insert("end", "\n")

    def _render_active_content(self, slide):
        self._imgs   = []          # release refs from the previous slide (let tk GC them)
        in_prompt    = False
        blank_pend   = False
        for raw in slide.split('\n'):
            line = raw.strip()
            if not line:
                blank_pend = True
                continue
            if blank_pend:
                self.text.insert("end", "\n")
                blank_pend = False
            # A line that is only an image:  ![alt](data:...  |  img:N  |  local path)
            m_img = re.match(r'^!\[[^\]]*\]\((.+)\)\s*$', line)
            if m_img:
                in_prompt = False
                target = m_img.group(1).strip()
                if target.startswith("img:"):
                    target = self._img_store.get(target[4:], target)
                elif target.startswith("data:"):
                    self._collapse_images(line)  # cache in store
                self._insert_image(target)
                continue
            if line.startswith('> '):
                if not in_prompt:
                    self.text.insert("end", "❝  SPEAKER PROMPT\n", "prompt_header")
                    in_prompt = True
                self._insert_rich(line[2:], "prompt_body")
            else:
                in_prompt = False
                if   line.startswith('# '):         self._insert_rich(line[2:],  "h1")
                elif line.startswith('## '):         self._insert_rich(line[3:],  "h2")
                elif line.startswith(('- ', '* ')): self._insert_rich('  •  ' + line[2:], "bullet")
                else:                                self._insert_rich(line,      "body")

    # ── IMAGES IN NOTES ──────────────────────────────────────────────────────

    def _collapse_images(self, text):
        """Replace ![alt](data:image/...) with ![alt](img:N) so raw base64 never
        bloats or corrupts the editor while editing."""
        if not text:
            return ""

        def _repl(m):
            alt = m.group(1) or "photo"
            url = m.group(2).strip()
            clean_url = re.sub(r'\s+', '', url)
            matched_id = None
            for k, v in self._img_store.items():
                if v == clean_url or v == url:
                    matched_id = k
                    break
            if not matched_id:
                matched_id = str(len(self._img_store) + 1)
                self._img_store[matched_id] = clean_url
            label = alt if alt and alt != "image" else f"photo {matched_id}"
            return f"![{label}](img:{matched_id})"

        return re.sub(r'!\[([^\]]*)\]\((data:image\/[^)]+)\)', _repl, text)

    def _expand_images(self, text):
        """Expand ![alt](img:N) back into ![alt](data:image/...) using _img_store."""
        if not text:
            return ""

        def _repl(m):
            alt = m.group(1) or "photo"
            token_id = m.group(2)
            if token_id in self._img_store:
                return f"![{alt}]({self._img_store[token_id]})"
            return m.group(0)

        return re.sub(r'!\[([^\]]*)\]\(img:(\d+)\)', _repl, text)

    def _load_image(self, src):
        """Turn an image markdown target into a tk image object, scaled to fit the
        active card. Accepts data: URLs (from the phone editor) and local file
        paths (desktop). Uses Pillow for smooth scaling / broad formats when it is
        installed, else falls back to tk.PhotoImage (PNG/GIF) with integer
        subsampling. Never touches the network. Returns None if it can't decode."""
        import base64, io
        # Available width inside the card; winfo_width is 1 before first layout.
        try:
            avail = self.text.winfo_width() - 44
        except Exception:                    # noqa: BLE001
            avail = 0
        if avail < 120:
            avail = 560
        max_h = 380

        if src.startswith("img:"):
            token_id = src[4:]
            src = self._img_store.get(token_id, src)

        # Every remote keystroke re-renders the card; decoding + resizing each
        # photo again made typing on the phone lag on the overlay. Reuse them.
        key = (hash(src), len(src), avail, max_h)
        cached = self._img_cache.get(key)
        if cached is not None:
            return cached
        img = self._decode_image(src, avail, max_h)
        if img is not None:
            if len(self._img_cache) >= 48:
                self._img_cache.pop(next(iter(self._img_cache)))   # drop oldest
            self._img_cache[key] = img
        return img

    def _decode_image(self, src, avail, max_h):
        import base64, io
        data = None
        if src.startswith("data:"):
            try:
                data = base64.b64decode(src.split(",", 1)[1])
            except Exception:                # noqa: BLE001
                return None
        else:
            # local file only — do not fetch http(s), keep the overlay offline
            if os.path.exists(src):
                try:
                    with open(src, "rb") as f:
                        data = f.read()
                except Exception:            # noqa: BLE001
                    return None
            else:
                return None

        # Preferred path: Pillow (smooth resize, handles JPEG/WebP/etc.)
        try:
            from PIL import Image, ImageTk
            im = Image.open(io.BytesIO(data)); im.load()
            if im.mode not in ("RGB", "RGBA"):
                im = im.convert("RGBA" if "A" in im.getbands() else "RGB")
            scale = min(1.0, avail / im.width, max_h / im.height)
            if scale < 1.0:
                im = im.resize((max(1, int(im.width * scale)),
                                max(1, int(im.height * scale))), Image.LANCZOS)
            return ImageTk.PhotoImage(im)
        except Exception:                    # noqa: BLE001 — Pillow absent or format unsupported
            pass

        # Fallback: built-in tk image (PNG/GIF), integer downscale only
        try:
            b64 = base64.b64encode(data).decode("ascii")
            img = tk.PhotoImage(data=b64)
            factor = 1
            while img.width() // factor > avail or img.height() // factor > max_h:
                factor += 1
            if factor > 1:
                img = img.subsample(factor, factor)
            return img
        except Exception:                    # noqa: BLE001
            return None

    def _insert_image(self, src):
        img = self._load_image(src)
        if img is None:
            self.text.insert("end", "🖼  [image unavailable]\n", "body")
            return
        self._imgs.append(img)               # hold a ref or tk garbage-collects it
        self.text.insert("end", "\n")
        self.text.image_create("end", image=img)
        self.text.insert("end", "\n")

    def render_slide(self):
        # NOTE: do NOT stop auto-scroll / voice here. render_slide() runs on every
        # remote sync update too — killing the highlight on each Firebase poll is
        # what broke "click a word and keep scrolling". Following is stopped only
        # on real navigation (see navigate / navigate_to / load_file).

        readonly = getattr(self, "_readonly", False)  # read-only = notes text only

        # ── PREV CARD ──
        if self.current > 0 and not readonly:
            prev_title   = self._extract_title(self.slides[self.current - 1]) or ""
            prev_preview = self._preview_text(self.slides[self.current - 1])
            self._prev_nav.config(
                text=f"◀  SLIDE {self.current}  ·  {prev_title.upper()}")
            self._prev_text.config(text=prev_preview)
            self._prev_card.grid()
        else:
            self._prev_card.grid_remove()

        # ── ACTIVE CARD ──
        self._manuscript_lbl.config(
            text=f"ACTIVE MANUSCRIPT  ·  SLIDE {self.current + 1}")
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self._render_active_content(self.slides[self.current])
        self.text.config(state="disabled", cursor="arrow")

        # ── NEXT CARD ──
        if self.current < len(self.slides) - 1 and not readonly:
            next_title   = self._extract_title(self.slides[self.current + 1]) or ""
            next_preview = self._preview_text(self.slides[self.current + 1])
            self._next_nav.config(
                text=f"▶  SLIDE {self.current + 2}  ·  {next_title.upper()}")
            self._next_text.config(text=next_preview)
            self._next_card.grid()
        else:
            self._next_card.grid_remove()

        self._update_statusbar()
        self._update_progress()
        self._build_autoscroll_words()
        if getattr(self, "_ai_full", False):         # AI answer owns the card
            self._prev_card.grid_remove()
            self._next_card.grid_remove()
            self._manuscript_lbl.config(text="✦  AI ANSWER")

    def _update_statusbar(self):
        title = self._extract_title(self.slides[self.current]) or ""
        text  = f"SLIDE {self.current + 1} / {len(self.slides)}"
        if title:
            text += f"  ›  {title.upper()}"
        self._breadcrumb.config(text=text)

    # ── NAVIGATION ───────────────────────────────────────────────────────────

    def _stop_following(self):
        """Stop auto-scroll / voice and clear the highlight (used on navigation)."""
        if self._autoscroll_active:
            self._autoscroll_active = False
            if self._autoscroll_after:
                self.root.after_cancel(self._autoscroll_after)
                self._autoscroll_after = None
            self._auto_btn.config(text="▶  AUTO", bg=C["on_s"], fg=C["bg"])
        if self._voice_active:
            self._stop_voice()
        self.text.config(state="normal")
        self.text.tag_remove("autoscroll_hl", "1.0", "end")
        self.text.config(state="disabled")

    def navigate(self, delta):
        if self._editing or self._copilot_active:
            return
        new = self.current + delta
        if 0 <= new < len(self.slides):
            self._stop_following()
            self.current = new
            self.render_slide()

    def navigate_to(self, index):
        if 0 <= index < len(self.slides):
            self._stop_following()
            self.current = index
            self.render_slide()

    # ── INLINE EDITING (two-way sync) ────────────────────────────────────────

    def _toggle_readonly(self):
        self._readonly = not self._readonly
        if self._readonly:
            if self._editing:
                self._commit_edit()
            if self._logs_visible:
                self._hide_logs()
            self._readonly_btn.config(
                text="READ ONLY", bg="#dcc661", fg="#141314",
                activebackground="#dcc661", activeforeground="#141314")
            self.text.config(state="disabled")
            # Notes text only: drop sidebar, button bar, header, prev/next cards;
            # the top bar just shows an "R" badge.
            self._sidebar.pack_forget()
            self._statusbar.pack_forget()
            self._manuscript_lbl.grid_remove()
            self._prev_card.grid_remove()
            self._next_card.grid_remove()
            self._ro_badge.pack(side="left", padx=(8, 0))
            print("[Mode] READ ONLY mode activated - drag anywhere to move")
        else:
            self._readonly_btn.config(
                text="EDITABLE", bg="#252829", fg="#ffffff",
                activebackground=C["primary"], activeforeground=C["bg"])
            self._ro_badge.pack_forget()
            self._sidebar.pack(side="left", fill="y", before=self._main_col)
            self._statusbar.pack(fill="x", before=self._vp)
            self._manuscript_lbl.grid()
            self.text.config(state="normal", cursor="arrow")
            self.render_slide()
            if hasattr(self, "_breadcrumb") and self._breadcrumb.winfo_exists():
                self._breadcrumb.config(text="EDITABLE: CLICK TEXT TO EDIT", fg=C["primary"])
                self.root.after(2000, self._update_statusbar)
            print("[Mode] EDITABLE mode activated - click text to edit notes")

    def _on_content_drag_start(self, event):
        if getattr(self, "_readonly", False):
            self._start_drag(event)
            return "break"

    def _on_content_drag_motion(self, event):
        if getattr(self, "_readonly", False):
            self._do_drag(event)
            return "break"

    def _on_text_click(self, event):
        """Single click on the active card.

        While following along (voice / auto-scroll) a click re-seeks the
        highlight to that word. Otherwise it drops straight into edit mode
        with the caret placed where you clicked (unless in read-only mode).
        """
        if self._editing:
            return              # already editing — let default caret placement run
        if getattr(self, "_readonly", False):
            self._start_drag(event)
            return "break"      # READ ONLY: drag window instead of entering edit mode!
        if self._copilot_active:
            return "break"      # copilot owns the card; no edit/seek
        if self._voice_active or self._autoscroll_active:
            return self._seek_word(event)
        self._enter_edit_mode(event)
        return "break"          # we place the caret ourselves

    def _on_text_motion(self, event):
        if getattr(self, "_readonly", False):
            self._do_drag(event)
            return "break"

    def _enter_edit_mode(self, event=None):
        """Edit the raw markdown of the current slide, with collapsed image tokens."""
        if self._editing or getattr(self, "_readonly", False):
            return
        if self._autoscroll_active:
            self._toggle_autoscroll()
        if self._voice_active:
            self._stop_voice()
        self._editing = True
        self.text.config(state="normal", cursor="xterm",
                         insertwidth=2, insertbackground=C["primary"])
        self.text.delete("1.0", "end")
        for tag in ("h1", "h2", "body", "bold", "bullet",
                    "prompt_header", "prompt_body", "keyword", "autoscroll_hl"):
            self.text.tag_remove(tag, "1.0", "end")

        editable = self._collapse_images(self.slides[self.current])
        self.text.insert("1.0", editable)

        self._manuscript_lbl.config(
            text=f"✏  EDITING  ·  SLIDE {self.current + 1}  ·  Esc or click away to save")
        self.text.focus_set()
        # Place the caret at the clicked screen position within the raw text.
        if event is not None:
            try:
                self.text.mark_set("insert",
                                   self.text.index(f"@{event.x},{event.y}"))
            except tk.TclError:
                pass
        self.text.see("insert")
        self.text.bind("<FocusOut>", self._commit_edit)
        self.text.bind("<Escape>",   self._commit_edit)
        self.text.bind("<KeyRelease>", self._on_edit_key)
        self.text.bind("<Control-v>", self._on_edit_paste)
        self.text.bind("<Control-V>", self._on_edit_paste)

    def _on_edit_paste(self, event=None):
        try:
            from PIL import ImageGrab
            img = ImageGrab.grabclipboard()
            if img is not None:
                if isinstance(img, list):
                    if img and isinstance(img[0], str) and img[0].lower().endswith(
                            ('.png', '.jpg', '.jpeg', '.bmp', '.gif', '.webp')):
                        from PIL import Image
                        img = Image.open(img[0])
                    else:
                        img = None
                if img is not None and hasattr(img, 'convert'):
                    import io, base64
                    im = img.convert('RGB')
                    max_dim = 1200
                    w, h = im.size
                    if w > max_dim or h > max_dim:
                        ratio = min(max_dim / w, max_dim / h)
                        new_w = max(1, int(w * ratio))
                        new_h = max(1, int(h * ratio))
                        im = im.resize((new_w, new_h), Image.Resampling.LANCZOS)
                    bio = io.BytesIO()
                    im.save(bio, format='JPEG', quality=85)
                    b64 = base64.b64encode(bio.getvalue()).decode('ascii')
                    data_url = f"data:image/jpeg;base64,{b64}"
                    img_id = str(len(self._img_store) + 1)
                    self._img_store[img_id] = data_url
                    md = f"\n![photo {img_id}](img:{img_id})\n"
                    self.text.insert("insert", md)
                    return "break"
        except Exception as e:
            print(f"[Paste] image paste error: {e}")

        # Check if clipboard has markdown text containing data URLs
        try:
            clip = self.root.clipboard_get()
            if clip and "](data:image/" in clip:
                collapsed = self._collapse_images(clip)
                self.text.insert("insert", collapsed)
                return "break"
        except Exception:
            pass

        return None

    def _commit_edit(self, event=None):
        if not self._editing:
            return
        self._editing = False
        if self._live_after:
            self.root.after_cancel(self._live_after)
            self._live_after = None
        new_content = self.text.get("1.0", "end-1c")
        new_content = self._expand_images(new_content)
        self.text.unbind("<FocusOut>")
        self.text.unbind("<Escape>")
        self.text.unbind("<KeyRelease>")
        self.text.unbind("<Control-v>")
        self.text.unbind("<Control-V>")
        self.text.config(cursor="arrow", insertwidth=0)
        # An edit may introduce `---` separators — re-split the edited slide.
        pieces = [s.strip() for s in re.split(r'\n\s*---\s*\n', new_content)
                  if s.strip()]
        if not pieces:
            pieces = [""]
        self.slides[self.current:self.current + 1] = pieces
        self.render_slide()
        self._broadcast_content()
        return "break"

    # ── OUTBOUND BROADCAST ───────────────────────────────────────────────────

    def _broadcast_content(self, content=None):
        """Push content (defaults to the committed deck) out to the active sync mode."""
        if content is None:
            content = "\n---\n".join(self.slides)
        self._last_synced = content        # echo guard for inbound listeners
        self._edit_guard_until = time.time() + 1.5   # ride out the PUT round-trip
        if self._sync_mode == "firebase":
            self._queue_firebase_put(content)
        elif self._sync_mode == "local":
            if self._ws_loop and self._ws_clients:
                self._ws_loop.call_soon_threadsafe(self._ws_broadcast, content)

    def _on_edit_key(self, event=None):
        """Keystroke while editing → schedule a debounced live broadcast."""
        if self._live_after:
            self.root.after_cancel(self._live_after)
        self._live_after = self.root.after(220, self._live_broadcast)

    def _live_broadcast(self):
        """Send the in-progress edit buffer (uncommitted) to the web UI live."""
        self._live_after = None
        if not self._editing:
            return
        buffer = self.text.get("1.0", "end-1c")
        buffer = self._expand_images(buffer)
        parts  = list(self.slides)
        if 0 <= self.current < len(parts):
            parts[self.current] = buffer
        else:
            parts = [buffer]
        self._broadcast_content("\n---\n".join(parts))

    def _queue_firebase_put(self, content):
        """Hand content to one writer thread that always PUTs the newest value.
        A thread per PUT let a slow older write land after a newer one; this
        also coalesces bursts of keystrokes into a single write."""
        with self._fb_put_lock:
            self._fb_put_pending = content
            if self._fb_put_busy:
                return
            self._fb_put_busy = True
        threading.Thread(target=self._firebase_writer, name="fb-writer", daemon=True).start()

    def _firebase_writer(self):
        while True:
            with self._fb_put_lock:
                content, self._fb_put_pending = self._fb_put_pending, None
                if content is None:
                    self._fb_put_busy = False
                    return
            self._firebase_put(content)

    def _firebase_put(self, content):
        try:
            self._fb_session().put(f"{self._firebase_url}/overlay/content.json",
                                   data=json.dumps(content), timeout=5)
        except Exception as e:
            print(f"[Firebase] push failed: {type(e).__name__}: {e}")

    def _ws_broadcast(self, content):
        """Runs inside the WS asyncio loop — fan out to all clients."""
        for ws in list(self._ws_clients):
            asyncio.create_task(self._ws_send_safe(ws, content))

    async def _ws_send_safe(self, ws, content):
        try:
            await ws.send(content)
        except Exception:
            self._ws_clients.discard(ws)

    # ── FILE LOADING ─────────────────────────────────────────────────────────

    def load_file(self, path=None):
        if path is None:
            path = filedialog.askopenfilename(
                title="Open notes file",
                filetypes=[("Text files", "*.txt"), ("All files", "*.*")])
        if not path or not os.path.exists(path):
            return
        # utf-8-sig strips a BOM so a Notepad-saved file's first heading isn't
        # prefixed with a stray ﻿ character.
        with open(path, encoding="utf-8-sig") as f:
            content = f.read().replace('\r\n', '\n').replace('\r', '\n')
        parsed       = [s.strip() for s in re.split(r'\n\s*---\s*\n', content)
                        if s.strip()]
        self.slides  = parsed if parsed else ["# Empty file\n\nNo slides found."]
        self.current = 0
        # Loading a deck while copilot owns the card: stash it but stay in copilot.
        if self._copilot_active:
            return
        self._stop_following()
        self.render_slide()
        self.root.focus_force()

    # ── LOGS PANEL ───────────────────────────────────────────────────────────

    def _toggle_logs_panel(self):
        if self._logs_visible: self._hide_logs()
        else:                  self._show_logs()

    def _hide_logs(self):
        self._logs_visible = False
        if self._logs_frame and self._logs_frame.winfo_exists():
            self._logs_frame.place_forget()
        self._set_active_tab("notes")

    def _show_logs(self):
        self._logs_visible = True
        if self._logs_frame and self._logs_frame.winfo_exists():
            self._logs_frame.destroy()

        frame = tk.Frame(self._main_col, bg=C["bar"])
        frame.place(relx=0, rely=0, relwidth=1, relheight=1)
        self._logs_frame = frame

        tk.Label(frame, text="SLIDE SWITCHER",
                 bg=C["bar"], fg=C["outline"],
                 font=(LABEL, 8, "bold")).pack(pady=(14, 4))
        tk.Frame(frame, bg=C["outline"], height=1).pack(fill="x", padx=12)

        lf = tk.Frame(frame, bg=C["bar"])
        lf.pack(fill="both", expand=True, padx=10, pady=8)

        sb = tk.Scrollbar(lf)
        sb.pack(side="right", fill="y")

        lb = tk.Listbox(lf, bg=C["bar"], fg=C["on_s"],
                        selectbackground=C["primary"],
                        selectforeground=C["bg"],
                        font=(SANS, 11), bd=0, relief="flat",
                        activestyle="none", highlightthickness=0,
                        yscrollcommand=sb.set)
        lb.pack(fill="both", expand=True)
        sb.config(command=lb.yview)

        for i, slide in enumerate(self.slides):
            t = self._extract_title(slide) or f"Slide {i + 1}"
            lb.insert(tk.END, f"  {i + 1}.  {t}")

        lb.selection_set(self.current)
        lb.see(self.current)

        def go(e):
            sel = lb.curselection()
            if sel:
                self.navigate_to(sel[0])
                self._hide_logs()

        lb.bind("<Double-1>", go)
        lb.bind("<Return>",   go)

        tk.Button(frame, text="✕  Close", command=self._hide_logs,
                  bg=C["bar"], fg=C["on_sv"], bd=0, font=(LABEL, 8),
                  relief="flat", cursor="hand2").pack(pady=(0, 10))

    # ── REMOTE SYNC ──────────────────────────────────────────────────────────

    def _apply_remote_content(self, content):
        self._remote_latest = content
        if self._editing or time.time() < self._edit_guard_until:
            # don't clobber an in-progress / just-finished local edit; a push stream
            # delivers each change once, so re-check until the edit is done
            self.root.after(400, lambda: self._remote_latest == content
                            and content != self._last_synced
                            and self._apply_remote_content(content))
            return
        self._last_synced = content   # mark seen only now that we're actually applying
        content = content.replace('\r\n', '\n').replace('\r', '\n')
        parsed  = [s.strip() for s in re.split(r'\n\s*---\s*\n', content)
                   if s.strip()]
        if not parsed:
            parsed = [""]   # all text deleted on the phone → blank the card, don't keep stale text
        self.slides  = parsed
        self.current = min(self.current, len(parsed) - 1)
        # Copilot owns the card while active — stash the updated deck but don't
        # repaint over the streaming answer. The teleprompter is repainted by the
        # render_slide() inside _stop_copilot when the user leaves copilot mode.
        if self._copilot_active:
            return
        self.render_slide()

    # ── REMOTE COMMANDS (phone UI controls) ─────────────────────────────────

    def _handle_remote_cmd(self, data):
        if not isinstance(data, dict):
            return
        ts = data.get("ts", 0)
        if not isinstance(ts, (int, float)):
            return
        if ts and ts <= self._last_cmd_ts:
            return
        self._last_cmd_ts = ts

        cmd = data.get("cmd")
        print(f"[RemoteCmd] {cmd} | {data}")
        if cmd == "navigate":
            delta = data.get("delta", 0)
            if isinstance(delta, int) and delta:
                self.navigate(delta)
        elif cmd == "navigate_to":
            idx = data.get("index", 0)
            if isinstance(idx, int):
                self.navigate_to(idx)
        elif cmd == "scroll":
            delta = data.get("delta", 0)
            if isinstance(delta, (int, float)) and delta:
                self._scroll_text(int(delta))
        elif cmd == "scroll_to":
            frac = data.get("fraction")
            if isinstance(frac, (int, float)):
                self.text.yview_moveto(max(0.0, min(1.0, float(frac))))
        elif cmd == "opacity":
            val = data.get("value")
            if isinstance(val, (int, float)):
                self._on_opacity(str(max(0, min(100, int(val)))))
        elif cmd == "font":
            delta = data.get("delta", 0)
            if isinstance(delta, int) and delta:
                self._change_font(delta)
        elif cmd == "screenshot":
            req_id = data.get("req_id", "")
            threading.Thread(target=self._capture_and_send_screenshot,
                             args=(req_id,), daemon=True).start()
        elif cmd == "rec_start":
            self._rec_start(str(data.get("req_id", ""))[:64])
        elif cmd == "rec_stop":
            self._rec_stop(str(data.get("req_id", ""))[:64])
        elif cmd == "ai_toggle":
            self._ai_set(bool(data.get("on")))
        elif cmd == "ai_answer_now":
            if self._ai_engine is not None:
                self._ai_engine.answer_now()
        elif cmd == "ai_ask":
            q = data.get("text")
            if isinstance(q, str) and q.strip() and self._ai_engine is not None:
                self._ai_engine.ask(q[:2000])
        elif cmd == "ai_reset":
            self._ai_reset()
        elif cmd == "ai_dismiss":
            self._ai_dismiss()
        elif cmd == "ai_edit":
            text, turn = data.get("text"), data.get("turn")
            if isinstance(text, str):
                self._ai_edit(text, turn if isinstance(turn, int) else None)
        elif cmd == "ai_scroll":
            self._ai_scroll(data)
        elif cmd == "ai_mode":
            gap = data.get("gap")
            self._ai_set_mode(bool(data.get("auto")),
                              gap if isinstance(gap, (int, float)) else None)
        elif cmd == "ai_context":
            text = data.get("text")
            if isinstance(text, str):
                self._ai_set_context(text)
        elif cmd == "ai_hello":
            self._ai_publish()

    def _scroll_text(self, delta):
        units = max(1, min(50, abs(delta)))
        if delta > 0:
            self.text.yview_scroll(units, "units")
        elif delta < 0:
            self.text.yview_scroll(-units, "units")

    def _take_screenshot_data_url(self):
        import base64, io
        from PIL import Image

        im = None
        # Primary method: PIL ImageGrab (DPI-aware, multi-monitor support on Windows)
        try:
            from PIL import ImageGrab
            im = ImageGrab.grab(all_screens=True)
        except Exception as e:
            print(f"[Screenshot] ImageGrab failed ({e}), trying Win32 GDI...")

        # Fallback method: Win32 GDI BitBlt
        if im is None:
            import ctypes, ctypes.wintypes
            user32 = ctypes.windll.user32
            gdi32 = ctypes.windll.gdi32

            vx = user32.GetSystemMetrics(76)  # SM_XVIRTUALSCREEN
            vy = user32.GetSystemMetrics(77)  # SM_YVIRTUALSCREEN
            vw = user32.GetSystemMetrics(78)  # SM_CXVIRTUALSCREEN
            vh = user32.GetSystemMetrics(79)  # SM_CYVIRTUALSCREEN
            if vw <= 0 or vh <= 0:
                vw = user32.GetSystemMetrics(0)  # SM_CXSCREEN
                vh = user32.GetSystemMetrics(1)  # SM_CYSCREEN
                vx, vy = 0, 0

            hdc = user32.GetDC(0)
            memdc = gdi32.CreateCompatibleDC(hdc)
            hbmp = gdi32.CreateCompatibleBitmap(hdc, vw, vh)
            old_bmp = gdi32.SelectObject(memdc, hbmp)

            try:
                gdi32.BitBlt(memdc, 0, 0, vw, vh, hdc, vx, vy, 0x00CC0020 | 0x40000000)

                class BITMAPINFOHEADER(ctypes.Structure):
                    _fields_ = [
                        ('biSize', ctypes.wintypes.DWORD), ('biWidth', ctypes.wintypes.LONG),
                        ('biHeight', ctypes.wintypes.LONG), ('biPlanes', ctypes.wintypes.WORD),
                        ('biBitCount', ctypes.wintypes.WORD), ('biCompression', ctypes.wintypes.DWORD),
                        ('biSizeImage', ctypes.wintypes.DWORD), ('biXPelsPerMeter', ctypes.wintypes.LONG),
                        ('biYPelsPerMeter', ctypes.wintypes.LONG), ('biClrUsed', ctypes.wintypes.DWORD),
                        ('biClrImportant', ctypes.wintypes.DWORD)
                    ]

                bmi = BITMAPINFOHEADER()
                bmi.biSize = ctypes.sizeof(BITMAPINFOHEADER)
                bmi.biWidth = vw
                bmi.biHeight = -vh  # top-down DIB
                bmi.biPlanes = 1
                bmi.biBitCount = 32
                bmi.biCompression = 0

                buf = ctypes.create_string_buffer(vw * vh * 4)
                gdi32.GetDIBits(memdc, hbmp, 0, vh, buf, ctypes.byref(bmi), 0)
                im = Image.frombuffer('RGBA', (vw, vh), buf, 'raw', 'BGRA', 0, 1).convert('RGB')
            finally:
                gdi32.SelectObject(memdc, old_bmp)
                gdi32.DeleteObject(hbmp)
                gdi32.DeleteDC(memdc)
                user32.ReleaseDC(0, hdc)

        if im.mode != 'RGB':
            im = im.convert('RGB')

        # Limit maximum dimension to 1920 to keep upload small (~50-150KB) for instant sync
        max_dim = 1920
        w, h = im.size
        if w > max_dim or h > max_dim:
            ratio = min(max_dim / w, max_dim / h)
            new_w = max(1, int(w * ratio))
            new_h = max(1, int(h * ratio))
            # reducing_gap: shrink by a cheap integer factor first, then filter —
            # several times faster than a full LANCZOS pass, same look on screen text
            im = im.resize((new_w, new_h), Image.Resampling.LANCZOS, reducing_gap=2.0)

        bio = io.BytesIO()
        # optimize=True re-encodes for a few % smaller files at ~2x the encode time
        im.save(bio, format='JPEG', quality=85)
        b64 = base64.b64encode(bio.getvalue()).decode('ascii')
        return f"data:image/jpeg;base64,{b64}", im

    def _copy_image_to_system_clipboard(self, im):
        try:
            import ctypes, io
            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            kernel32.GlobalAlloc.restype = ctypes.c_void_p
            kernel32.GlobalLock.restype = ctypes.c_void_p
            kernel32.GlobalLock.argtypes = [ctypes.c_void_p]
            kernel32.GlobalUnlock.argtypes = [ctypes.c_void_p]
            user32.SetClipboardData.argtypes = [ctypes.c_uint, ctypes.c_void_p]

            bio = io.BytesIO()
            im.convert('RGB').save(bio, 'BMP')
            data = bio.getvalue()[14:]  # BMP header is 14 bytes; rest is DIB
            size = len(data)
            hmem = kernel32.GlobalAlloc(0x0002, size)  # GMEM_MOVEABLE
            if not hmem:
                return False
            ptr = kernel32.GlobalLock(hmem)
            if not ptr:
                kernel32.GlobalFree(hmem)
                return False
            ctypes.memmove(ptr, data, size)
            kernel32.GlobalUnlock(hmem)
            if not user32.OpenClipboard(0):
                kernel32.GlobalFree(hmem)
                return False
            user32.EmptyClipboard()
            user32.SetClipboardData(8, hmem)  # CF_DIB = 8
            user32.CloseClipboard()
            return True
        except Exception as e:
            print(f"[Screenshot] Local clipboard copy skipped: {e}")
            return False

    def _capture_and_send_screenshot(self, req_id=""):
        try:
            if not req_id:
                req_id = f"shot_{int(time.time()*1000)}"
            print(f"[Screenshot] Capturing screen for req {req_id}...")
            data_url, im = self._take_screenshot_data_url()
            payload = {
                "req_id": req_id,
                "ts": time.time(),
                "image": data_url
            }
            if (self._sync_mode == "firebase" or not self._sync_mode) and self._firebase_url:
                r = self._fb_session().put(f"{self._firebase_url}/overlay/screenshot.json",
                                           data=json.dumps(payload), timeout=10)
                print(f"[Screenshot] Pushed screenshot to Firebase (HTTP {r.status_code})")
            if self._sync_mode == "local" or (self._ws_loop and self._ws_clients):
                msg = json.dumps({"type": "screenshot", **payload})
                self._ws_loop.call_soon_threadsafe(self._ws_broadcast, msg)
                print(f"[Screenshot] Broadcasted screenshot to WS clients")
            # local clipboard copy last — the phone is waiting on the upload above
            if im is not None:
                self._copy_image_to_system_clipboard(im)
        except Exception as e:
            print(f"[Screenshot] Error: {type(e).__name__}: {e}")

    # ── SYSTEM-AUDIO RECORDING (phone "Record" button) ───────────────────────
    # rec_start: capture what the PC is playing (WASAPI loopback, not the mic)
    # and transcribe it offline with Vosk. rec_stop: send the transcript back to
    # the phone, which copies it to the phone's clipboard. Capture, speech
    # recognition and network writes all run on worker threads; only the badge
    # is touched on the tk thread.

    def _rec_start(self, req_id):
        try:
            from recorder import SystemAudioRecorder
        except Exception as e:                       # noqa: BLE001
            print(f"[Rec] recorder import failed: {type(e).__name__}: {e}")
            self._rec_publish_async("rec_status", {
                "req_id": req_id, "state": "error",
                "detail": "Recorder is missing from this build of the overlay"})
            return
        if self._rec is None:
            self._rec = SystemAudioRecorder(_app_dir())
        self._rec_req_id = req_id
        if self._rec.active:
            # Phone page reloaded mid-recording: keep going under the new id.
            self._rec_publish_async("rec_status", {
                "req_id": req_id, "state": "recording", "detail": ""})
            return
        print(f"[Rec] start {req_id}")
        self._rec.start(lambda state, detail="", rid=req_id:
                        self._rec_on_status(rid, state, detail))

    def _rec_on_status(self, req_id, state, detail):
        """Runs on the recorder thread."""
        print(f"[Rec] {state} {detail}")
        if state == "stopped":
            self.root.after(0, lambda: self._rec_show_badge(False))
            return                                   # the transcript is the answer
        if req_id != self._rec_req_id:
            req_id = self._rec_req_id                # adopted by a reloaded phone page
        self._rec_publish("rec_status", {"req_id": req_id, "state": state,
                                         "detail": detail})
        self.root.after(0, lambda on=(state == "recording"): self._rec_show_badge(on))

    def _rec_stop(self, req_id):
        threading.Thread(target=self._rec_finish, args=(req_id,),
                         name="rec-finish", daemon=True).start()

    def _rec_stop_local(self):
        """REC badge clicked: stop now. The phone's Stop still gets the text."""
        if self._rec is not None:
            threading.Thread(target=self._rec.stop, name="rec-finish",
                             daemon=True).start()

    def _rec_finish(self, req_id):
        """Runs on a worker thread: stop, then hand the transcript to the phone."""
        if self._rec is not None and req_id and req_id == self._rec_req_id:
            text, err = self._rec.stop()             # idempotent: repeats re-send it
        else:
            text, err = "", "The overlay was not recording (was it restarted?)"
        print(f"[Rec] stop {req_id}: {len(text.split())} words"
              + (f", error: {err}" if err else ""))
        self._rec_publish("transcript", {"req_id": req_id, "text": text, "error": err})

    def _rec_publish_async(self, node, payload):
        threading.Thread(target=self._rec_publish, args=(node, payload),
                         name="rec-publish", daemon=True).start()

    def _rec_publish(self, node, payload):
        """Send to the phone over whichever channel is up (worker thread)."""
        payload = {**payload, "ts": time.time()}
        try:
            if self._sync_mode == "firebase" and self._firebase_url:
                r = self._fb_session().put(f"{self._firebase_url}/overlay/{node}.json",
                                           data=json.dumps(payload), timeout=10)
                if not r.ok:
                    print(f"[Rec] {node} push failed: HTTP {r.status_code}")
            if self._ws_loop and self._ws_clients:
                msg = json.dumps({"type": node, **payload})
                self._ws_loop.call_soon_threadsafe(self._ws_broadcast, msg)
        except Exception as e:                       # noqa: BLE001
            print(f"[Rec] {node} push failed: {type(e).__name__}: {e}")

    def _rec_show_badge(self, on):
        if self._rec_blink is not None:
            self.root.after_cancel(self._rec_blink)
            self._rec_blink = None
        if not on:
            self._rec_badge.pack_forget()
            return
        self._rec_badge.config(fg=C["red"])
        self._rec_badge.pack(side="left", padx=(8, 0))
        self._rec_blink_tick()

    def _rec_blink_tick(self):
        lit = self._rec_badge.cget("fg") == C["red"]
        self._rec_badge.config(fg=C["bar"] if lit else C["red"])
        self._rec_blink = self.root.after(700, self._rec_blink_tick)

    def start_firebase_sync(self, db_url):
        self._firebase_url  = db_url.rstrip("/")
        self._sync_version += 1
        self._sync_mode = "firebase"
        self._last_cmd_ts = time.time() * 1000
        v = self._sync_version
        self.root.after(0, self._show_live_badge)
        # Firebase REST streaming (Server-Sent Events): Firebase pushes each change
        # the moment it lands, over one long-lived connection per node. Replaces
        # polling /overlay.json, which re-downloaded every photo and the last
        # screenshot (~250 KB) over a fresh TLS connection several times a second.
        # Each node is streamed on its own so a big screenshot never rides along.
        for node, handler in (("content",  self._on_fb_content),
                              ("command",  self._on_fb_command),
                              ("presence", self._on_fb_presence)):
            threading.Thread(target=self._firebase_stream,
                             args=(self._firebase_url, node, handler, v),
                             name=f"fb-{node}", daemon=True).start()
        self._close_screen_share()
        self._seen_share_ids.clear()
        self._drain_share_events(v)
        threading.Thread(target=self._firebase_stream,
                         args=(self._firebase_url, "screen_share",
                               lambda value: self._on_fb_share(value, v), v),
                         name="fb-screen-share", daemon=True).start()
        self._ai_publish()   # overwrite any stale AI state a previous session left

    def _fb_session(self):
        """Shared keep-alive HTTP session for Firebase writes. Reusing the TLS
        connection makes a PUT ~75 ms instead of ~0.5-1 s for a fresh one."""
        if self._http is None:
            import requests
            self._http = requests.Session()
        return self._http

    def _firebase_stream(self, db_url, node, handler, version):
        try:
            import requests
        except ImportError:
            return
        url, backoff = f"{db_url}/overlay/{node}.json", 1.0
        while self._sync_version == version:
            try:
                # read timeout > Firebase's 30 s keep-alive, so a silent drop is noticed
                with requests.get(url, headers={"Accept": "text/event-stream"},
                                  stream=True, timeout=(10, 75)) as r:
                    if not r.ok:
                        raise RuntimeError(f"HTTP {r.status_code}")
                    self._fb_streams.add(node)
                    backoff = 1.0
                    value, event = None, None
                    # raw.readline(): Firebase streams without chunked encoding, and
                    # iter_lines() then buffers until the connection closes.
                    while True:
                        raw = r.raw.readline()
                        if not raw:
                            raise RuntimeError("stream closed")
                        if self._sync_version != version:
                            return
                        self._fb_last_ok = time.time()
                        line = raw.decode("utf-8", "replace").rstrip("\r\n")
                        if line.startswith("event:"):
                            event = line[6:].strip()
                        elif line.startswith("data:") and event in ("put", "patch"):
                            msg = json.loads(line[5:].strip())
                            value = self._fb_apply_event(value, event, msg.get("path", "/"),
                                                         msg.get("data"))
                            handler(value)
                        elif event in ("cancel", "auth_revoked"):
                            raise RuntimeError(f"stream {event}")
            except Exception as e:                   # noqa: BLE001 — reconnect on anything
                if self._sync_version != version:
                    return
                print(f"[Firebase] {node} stream: {type(e).__name__}: {e} — reconnecting")
            finally:
                self._fb_streams.discard(node)
            time.sleep(backoff)
            backoff = min(backoff * 2, 8.0)

    @staticmethod
    def _fb_apply_event(value, event, path, data):
        """Fold one SSE put/patch into the locally mirrored node value."""
        keys = [k for k in path.split("/") if k]
        if not keys:
            if event == "put" or not isinstance(value, dict):
                return data
            return {**value, **(data or {})}
        root = value if isinstance(value, dict) else {}
        node = root
        for k in keys[:-1]:
            if not isinstance(node.get(k), dict):
                node[k] = {}
            node = node[k]
        if event == "patch" and isinstance(node.get(keys[-1]), dict) and isinstance(data, dict):
            node[keys[-1]].update(data)
        elif data is None:
            node.pop(keys[-1], None)
        else:
            node[keys[-1]] = data
        return root

    def _on_fb_content(self, content):
        # NOTE: don't mark content as seen here — _apply_remote_content does that
        # only when it actually applies (and retries while a local edit is open).
        if isinstance(content, str) and content != self._last_synced:
            self.root.after(0, lambda c=content: self._apply_remote_content(c))

    def _on_fb_command(self, command):
        if isinstance(command, dict) and "cmd" in command:
            self.root.after(0, lambda d=dict(command): self._handle_remote_cmd(d))

    def _on_fb_presence(self, presence):
        # "peer present" = heartbeat keeps changing; track when it last did
        if presence is not None and presence != self._fb_presence_val:
            self._fb_presence_val = presence
            self._fb_presence_at  = time.time()

    def start_local_ws_server(self, port=8765):
        self._sync_version += 1
        self._sync_mode = "local"
        v = self._sync_version
        self.root.after(0, self._show_live_badge)
        threading.Thread(target=self._run_ws_server,
                         args=(port, v), daemon=True).start()

    def _run_ws_server(self, port, version):
        asyncio.run(self._ws_serve(port, version))

    async def _ws_serve(self, port, version):
        try:
            import websockets
        except ImportError:
            return

        MAX_MSG = 500_000   # 500 KB — guard against oversized / malicious payloads

        self._ws_loop    = asyncio.get_running_loop()
        self._ws_clients = set()

        async def handler(ws):
            self._ws_clients.add(ws)
            try:
                async for msg in ws:
                    if isinstance(msg, str) and self._sync_version == version:
                        if len(msg) > MAX_MSG:
                            print(f"[WebSocket] message dropped: {len(msg):,} bytes exceeds limit")
                            continue
                        try:
                            data = json.loads(msg)
                            if isinstance(data, dict) and "cmd" in data:
                                self.root.after(0, lambda d=data: self._handle_remote_cmd(d))
                                continue
                        except (json.JSONDecodeError, ValueError):
                            pass
                        self.root.after(0, lambda c=msg: self._apply_remote_content(c))
            finally:
                self._ws_clients.discard(ws)

        async with websockets.serve(handler, "0.0.0.0", port):
            while self._sync_version == version:
                await asyncio.sleep(0.5)
        self._ws_clients.clear()
        self._ws_loop = None

    def stop_sync(self):
        self._sync_version += 1
        self._sync_mode = None
        self.root.after(0, self._hide_live_badge)

    # ── LIVE BADGE ───────────────────────────────────────────────────────────

    def _show_live_badge(self):
        self._live_frame.pack(side="right", padx=(0, 10),
                              before=self._gear_btn)
        self._pulse_live()

    def _hide_live_badge(self):
        self._live_frame.pack_forget()

    def _sync_health(self):
        """Return (live, label, color). `live` (a peer is actively present) → pulse."""
        if self._sync_mode == "firebase":
            if "content" not in self._fb_streams:
                return False, "RECONNECTING…", C["yellow"]          # stream not connected
            if time.time() - self._fb_presence_at < 8:
                return True, "LIVE SYNCING", C["primary"]            # phone is on the line
            return False, "CONNECTED", C["on_sv"]                    # FB ok, no phone yet
        if self._sync_mode == "local":
            if self._ws_clients:
                return True, "LIVE SYNCING", C["primary"]
            return False, "WAITING FOR DEVICE", C["muted"]
        return False, "OFFLINE", C["muted"]

    def _pulse_live(self):
        if not self._sync_mode:
            return
        live, label, color = self._sync_health()
        self._live_state = not self._live_state
        # Pulse the dot only when a peer is live; otherwise hold it steady in `color`.
        dot_lit = self._live_state if live else True
        self._live_dot.config(fg=color if dot_lit else C["bar"])
        self._live_label.config(text=label, fg=color)
        self.root.after(700, self._pulse_live)

    # ── MEETING TIMER ────────────────────────────────────────────────────────

    def _tick_timer(self):
        if not self.root.winfo_exists():
            return
        self._elapsed += 1
        h, m, s = self._elapsed // 3600, (self._elapsed % 3600) // 60, self._elapsed % 60
        self.timer_label.config(text=f"{h:02d}:{m:02d}:{s:02d}")
        self.root.after(1000, self._tick_timer)

    # ── AUTO-SCROLL + WORD HIGHLIGHT ─────────────────────────────────────────

    def _build_autoscroll_words(self):
        self._autoscroll_words    = []
        self._word_texts          = []
        self._autoscroll_word_idx = 0
        self._autoscroll_tick     = 0
        content = self.text.get("1.0", "end")
        for m in re.finditer(r'\S+', content):
            self._autoscroll_words.append((
                f"1.0 + {m.start()} chars",
                f"1.0 + {m.end()} chars"))
            self._word_texts.append(self._normalize_word(m.group()))

    @staticmethod
    def _normalize_word(w):
        return re.sub(r'[^a-z0-9]', '', w.lower())

    def _on_speed_change(self, val):
        self._autoscroll_wpm = max(40, int(float(val)))
        if hasattr(self, "_speed_label"):
            self._speed_label.config(text=str(self._autoscroll_wpm))
        # Apply the new pace immediately instead of waiting out the current step.
        if self._autoscroll_active:
            if self._autoscroll_after:
                self.root.after_cancel(self._autoscroll_after)
            interval = int(2 * 60000 / max(40, self._autoscroll_wpm))
            self._autoscroll_after = self.root.after(interval, self._autoscroll_step)

    def _toggle_autoscroll(self):
        if self._copilot_active:
            return                           # copilot owns the card — mutually exclusive
        self._autoscroll_active = not self._autoscroll_active
        if self._autoscroll_active:
            if self._voice_active:
                self._stop_voice()           # auto + voice are mutually exclusive
            self._auto_btn.config(text="⏸  STOP", bg=C["primary"], fg=C["bg"])
            self._autoscroll_word_idx = 0
            self._autoscroll_step()
        else:
            self._auto_btn.config(text="▶  AUTO", bg=C["on_s"], fg=C["bg"])
            if self._autoscroll_after:
                self.root.after_cancel(self._autoscroll_after)
                self._autoscroll_after = None
            self.text.config(state="normal")
            self.text.tag_remove("autoscroll_hl", "1.0", "end")
            self.text.config(state="disabled")

    def _autoscroll_step(self):
        # Highlight-driven teleprompter: advance two words at a time and let the
        # viewport follow the highlight, paced by the speed slider (words/min).
        self._autoscroll_after = None
        if not self._autoscroll_active:
            return
        words = self._autoscroll_words
        idx   = self._autoscroll_word_idx
        n     = len(words)
        if not words or idx >= n:
            self._toggle_autoscroll()        # reached the end of the slide
            return
        span = min(2, n - idx)               # two words per step
        self._highlight_span(idx, span)
        self._autoscroll_word_idx = idx + span
        interval = int(span * 60000 / max(40, self._autoscroll_wpm))
        self._autoscroll_after = self.root.after(interval, self._autoscroll_step)

    def _highlight_span(self, start, count=1, scroll=True):
        """Highlight `count` words starting at index `start`; viewport follows it."""
        words = self._autoscroll_words
        if not words:
            return
        start = max(0, min(start, len(words) - 1))
        end   = min(len(words), start + max(1, count))
        self.text.config(state="normal")
        self.text.tag_remove("autoscroll_hl", "1.0", "end")
        self.text.tag_add("autoscroll_hl", words[start][0], words[end - 1][1])
        self.text.config(state="disabled")
        if scroll:
            self.text.see(words[end - 1][0])
            self.text.see(words[start][0])

    def _highlight_word(self, p, scroll=True):
        """Single-word highlight (voice sync + click-to-seek)."""
        self._highlight_span(p, 1, scroll)

    # ── VOICE SYNC (Vosk) ────────────────────────────────────────────────────

    def _toggle_voice(self):
        if self._copilot_active:
            return                           # copilot owns the card — mutually exclusive
        if self._voice_active:
            self._stop_voice()
        else:
            self._start_voice()

    def _start_voice(self):
        if self._autoscroll_active:
            self._toggle_autoscroll()        # auto + voice are mutually exclusive
        self._voice_active   = True
        self._voice_version += 1
        self._voice_btn.config(text="⏹  LISTENING", bg=C["primary"], fg=C["bg"])
        threading.Thread(target=self._voice_loop,
                         args=(self._voice_version,), daemon=True).start()

    def _stop_voice(self):
        self._voice_active   = False
        self._voice_version += 1
        self._voice_btn.config(text="🎤  SYNC", bg=C["on_s"], fg=C["bg"])
        self.text.config(state="normal")
        self.text.tag_remove("autoscroll_hl", "1.0", "end")
        self.text.config(state="disabled")

    def _voice_error(self, msg):
        self._voice_active = False
        self._voice_btn.config(text="🎤  SYNC", bg=C["on_s"], fg=C["bg"])
        print(f"[Voice] {msg}")

    def _find_vosk_model(self):
        base = _app_dir()
        candidates = []
        env = os.environ.get("VOSK_MODEL")
        if env:
            candidates.append(env)
        candidates.append(os.path.join(base, "model"))
        try:
            for name in sorted(os.listdir(base)):
                if name.startswith("vosk-model") and \
                   os.path.isdir(os.path.join(base, name)):
                    candidates.append(os.path.join(base, name))
        except OSError:
            pass
        for c in candidates:
            if c and os.path.isdir(c):
                return c
        return None

    def _voice_loop(self, version):
        try:
            import sounddevice as sd
            from vosk import Model, KaldiRecognizer, SetLogLevel
        except ImportError:
            self.root.after(0, lambda: self._voice_error(
                "vosk / sounddevice not installed — run: pip install -r requirements.txt"))
            return

        model_path = self._find_vosk_model()
        if not model_path:
            self.root.after(0, lambda: self._voice_error(
                "Vosk model not found. Download 'vosk-model-small-en-us' and unzip it "
                "next to overlay.py (as 'model/' or 'vosk-model-...'), "
                "or set VOSK_MODEL=<path>."))
            return

        try:
            SetLogLevel(-1)                  # silence Kaldi's verbose stderr
            model = Model(model_path)
            rec   = KaldiRecognizer(model, 16000)
            self._voice_spoken_count = 0
            with sd.RawInputStream(samplerate=16000, blocksize=1600,
                                   dtype="int16", channels=1) as stream:
                while self._voice_version == version:
                    data, _ = stream.read(1600)
                    buf = bytes(data)
                    if rec.AcceptWaveform(buf):
                        txt = json.loads(rec.Result()).get("text", "")
                        self._on_voice_text(txt, final=True)
                    else:
                        txt = json.loads(rec.PartialResult()).get("partial", "")
                        self._on_voice_text(txt, final=False)
        except Exception as e:
            self.root.after(0, lambda m=f"{type(e).__name__}: {e}":
                            self._voice_error(m))

    def _on_voice_text(self, text, final):
        """Runs in the mic thread — extract newly-spoken words, dispatch to UI."""
        if not self._voice_active:
            return
        words = text.split()
        if final:
            new = words[self._voice_spoken_count:]
            self._voice_spoken_count = 0
        else:
            stable = words[:-1]              # last word of a partial is unstable
            new    = stable[self._voice_spoken_count:]
            self._voice_spoken_count = len(stable)
        for w in new:
            nw = self._normalize_word(w)
            if nw:
                self.root.after(0, lambda x=nw: self._voice_advance(x))

    def _voice_advance(self, spoken):
        """Runs on the main thread — match a spoken word forward, move highlight.

        Conservative on purpose: a short lookahead and tight rules keep the
        highlight from leaping to a random later occurrence of a common word.
        """
        if not self._voice_active:
            return
        words = self._word_texts
        idx   = self._autoscroll_word_idx
        n     = len(words)
        if idx >= n:
            return
        LOOK  = 8                            # small lookahead → no far jumps
        end   = min(n, idx + LOOK)
        near  = idx + 2                      # "very close" cutoff for short words
        match = -1
        for p in range(idx, end):           # exact match first
            if words[p] == spoken:
                if len(spoken) <= 2 and p >= near:
                    continue                 # don't let "the/a/of/in" leap ahead
                match = p
                break
        if match < 0 and len(spoken) >= 5:  # fuzzy: long words only, tight & near
            for p in range(idx, min(n, idx + 5)):
                wt = words[p]
                if wt and abs(len(wt) - len(spoken)) <= 1 and \
                   self._lev(wt, spoken) <= 1:
                    match = p
                    break
        if match >= 0:
            self._highlight_word(match)
            self._autoscroll_word_idx = match + 1

    @staticmethod
    def _lev(a, b):
        """Levenshtein distance, early-exit beyond the matcher's threshold of 2."""
        if a == b:
            return 0
        if abs(len(a) - len(b)) > 2:
            return 3
        prev = list(range(len(b) + 1))
        for i, ca in enumerate(a, 1):
            cur = [i]
            for j, cb in enumerate(b, 1):
                cost = 0 if ca == cb else 1
                cur.append(min(prev[j] + 1, cur[j - 1] + 1, prev[j - 1] + cost))
            prev = cur
        return prev[len(b)]

    def _seek_word(self, event):
        """Click a word while following along → move the highlight pointer there."""
        if self._editing:
            return "break"
        click = self.text.index(f"@{event.x},{event.y}")
        for p, (a, b) in enumerate(self._autoscroll_words):
            if self.text.compare(click, ">=", a) and self.text.compare(click, "<", b):
                self._autoscroll_word_idx = p
                self._highlight_word(p)
                break
        return "break"

    # ── AI COPILOT (local, on-device) ────────────────────────────────────────
    #
    # A separate `copilot/` engine runs WASAPI loopback → faster-whisper → Qwen3
    # (Ollama) and streams the answer back here. All engine callbacks fire on
    # worker threads, so every one is marshalled onto the tk loop via root.after.

    def _toggle_copilot(self):
        if self._copilot_active:
            self._stop_copilot()
        else:
            self._start_copilot()

    def _start_copilot(self):
        try:
            from copilot import CopilotEngine
        except Exception as e:                       # noqa: BLE001
            print(f"[Copilot] engine import failed: {type(e).__name__}: {e}")
            self._manuscript_lbl.config(
                text="✦  COPILOT  ·  install deps: pip install -r requirements.txt")
            return
        if self._ai_on:
            self._ai_set(False)          # one AI at a time: both listen to the call

        # Copilot takes over the card — stop any teleprompter following / editing.
        self._stop_following()
        if self._editing:
            self._commit_edit()
        if self._logs_visible:
            self._hide_logs()

        self._copilot_active     = True
        self._copilot_status     = "idle"
        self._copilot_transcript = []
        self._copilot_question   = ""
        self._copilot_answer     = ""
        self._copilot_answer_epoch = 0      # drop stray tokens from an aborted stream
        self._copilot_editing    = False    # editing the pending-question panel?

        def after(fn):
            return lambda *a, **k: self.root.after(0, lambda: fn(*a, **k))

        self._copilot_last_heard = ""
        self._copilot_audio_at   = 0.0
        self._copilot_lines      = []
        self._copilot_partial    = ""
        self._copilot = CopilotEngine(
            on_status       =after(self._copilot_set_status),
            on_transcript   =after(self._copilot_on_transcript),
            on_utterance    =after(self._copilot_on_utterance),
            on_partial      =after(self._copilot_on_partial),
            on_answer_start =after(self._copilot_on_answer_start),
            on_thinking     =after(self._copilot_on_thinking),
            on_answer_token =after(self._copilot_on_answer_token),
            on_answer_done  =after(self._copilot_on_answer_done),
            on_error        =after(self._copilot_on_error),
            on_audio        =after(self._copilot_on_audio))
        self._copilot.start()
        self._register_copilot_hotkey()
        self._copilot_show_pane(True)
        self._copilot_clear_transcript()
        self._copilot_render()
        # _hide_logs() above may have reset the active tab to NOTES — reclaim the
        # COPILOT highlight (this won't re-tear-down: teardown is name != copilot).
        self._set_active_tab("copilot")

    def _stop_copilot(self, set_notes_tab=True):
        if not self._copilot_active:
            return
        if self._copilot_editing:
            self._copilot_exit_edit()        # restore the pane to a clean state
        self._copilot_active = False
        self._unregister_copilot_hotkey()
        if self._copilot is not None:
            self._copilot.stop()
            self._copilot = None
        self._copilot_show_pane(False)   # hide the live-transcript pane
        if set_notes_tab:
            self._set_active_tab("notes")
        self.render_slide()        # always restore the teleprompter card (row 0)

    # ── engine callbacks (already marshalled to the tk loop) ──────────────────
    def _copilot_set_status(self, status):
        if not self._copilot_active:
            return
        self._copilot_status = status
        self._copilot_update_header()
        # Keep the transcript-pane placeholder honest (loading vs listening vs
        # error) until the first real speech arrives.
        if not self._copilot_lines and not self._copilot_partial:
            self._copilot_render_transcript()

    def _copilot_on_transcript(self, buffer):
        # Full rolling buffer (used by the engine for LLM context). The visible
        # live transcript is appended incrementally in _copilot_on_utterance, and
        # the answer streams into self.text on F9 — so nothing to repaint here.
        if not self._copilot_active:
            return
        self._copilot_transcript = list(buffer)

    def _copilot_on_answer_start(self, question, epoch=0):
        if not self._copilot_active:
            return
        # New run owns the card now — record its epoch so late tokens from a
        # superseded (aborted/re-rolled) stream are dropped below.
        self._copilot_answer_epoch = epoch
        self._copilot_question    = question
        self._copilot_answer      = ""
        self._copilot_think_open  = False
        self._copilot_answer_open = False
        # Hold the widget "normal" for the whole stream (re-disabled in _done) so
        # tokens don't flip state on every chunk. The card has no caret
        # (insertwidth=0) and clicks are swallowed by _on_text_click during
        # copilot, so leaving it normal can't be edited by the user.
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("end", question.strip() + "\n", "h2")
        self.text.insert("end", "\n")
        self.text.see("1.0")        # show the top of the new answer; do NOT follow
        self._copilot_update_header()

    def _copilot_on_thinking(self, token, epoch=0):
        """Live reasoning preview — stream it (dim/italic) so you can start framing
        a reply before the polished answer is ready."""
        if not self._copilot_active or epoch != self._copilot_answer_epoch:
            return
        if not self._copilot_think_open:
            self.text.insert("end", "💭  THINKING…\n", "prompt_header")
            self._copilot_think_open = True
        self.text.insert("end", token, "copilot_think")
        # No auto-scroll — the user controls the viewport while it streams.

    def _copilot_on_answer_token(self, token, epoch=0):
        if not self._copilot_active or epoch != self._copilot_answer_epoch:
            return
        # First answer token: if reasoning was shown above, label the answer so the
        # two are visually separated; otherwise stream the answer straight in.
        if not self._copilot_answer_open:
            if self._copilot_think_open:
                self.text.insert("end", "\n\n✦  ANSWER\n", "prompt_header")
            self._copilot_answer_open = True
        self._copilot_answer += token
        self.text.insert("end", token, "body")
        # No auto-scroll while generating — let the user scroll at their own pace.

    def _copilot_on_answer_done(self, epoch=0):
        if not self._copilot_active or epoch != self._copilot_answer_epoch:
            return
        self.text.config(state="disabled")     # re-lock after the streamed answer
        self._copilot_update_header()

    def _copilot_on_error(self, msg):
        print(f"[Copilot] {msg}")
        if self._copilot_active:
            self._copilot_status = f"error — {msg}"
            self._copilot_update_header()
            if not self._copilot_lines and not self._copilot_partial:
                self._copilot_render_transcript()

    # ── trigger + rendering ───────────────────────────────────────────────────
    def _copilot_trigger(self):
        if not self._copilot_active or not self._copilot:
            return
        # While editing the question, Enter / Ctrl+Enter mean "commit + send" — not
        # "trigger on the raw pending speech". (Plain Enter is already intercepted by
        # the edit-box binding; this also covers the global Ctrl+Enter hotkey.)
        if self._copilot_editing:
            self._copilot_commit_edit()
            return
        self._copilot.trigger()

    def _copilot_reset(self):
        """F10 — start a fresh conversation: wipe the LLM memory and clear the
        on-screen transcript + answer."""
        if not self._copilot_active or not self._copilot:
            return
        if self._copilot_editing:
            self._copilot_exit_edit()        # drop any in-progress question edit
        self._copilot.reset_conversation()
        self._copilot_lines    = []
        self._copilot_partial  = ""
        self._copilot_question = ""
        self._copilot_answer   = ""
        self._copilot_render_transcript()        # transcript pane → placeholder
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("end", "💬  NEW CONVERSATION\n", "prompt_header")
        self.text.insert("end", "Memory cleared. Press Enter to answer the next "
                                "question.", "body")
        self.text.config(state="disabled")

    def _copilot_on_audio(self, rms, device_name):
        """Throttled (~3 Hz) audio-activity heartbeat from the capture layer."""
        if not self._copilot_active:
            return
        self._copilot_audio_rms = rms
        self._copilot_audio_at  = time.monotonic()
        if device_name:
            self._copilot_device = device_name
        # Refresh the header only while idle/listening — never interrupt a stream.
        if self._copilot_status in ("listening", "idle"):
            self._copilot_update_header()

    def _copilot_update_header(self):
        # If the global hook failed (e.g. no admin), Enter only fires while the
        # overlay is focused — tell the user instead of silently to stdout.
        f9 = "Enter" if self._copilot_hotkey else "Enter (focus overlay)"
        st = self._copilot_status
        if self._copilot_editing:
            label = "✦  COPILOT  ·  ✎ EDITING QUESTION  ·  Enter sends · Esc cancels"
        elif st == "generating":
            label = "✦  COPILOT  ·  ✦ GENERATING…"
        elif st.startswith("loading") or st == "idle":
            label = "✦  COPILOT  ·  ⏳ LOADING MODEL…"
        elif st.startswith("error"):
            label = f"✦  COPILOT  ·  ⚠ {st[8:]}"
        elif st == "listening":
            fresh   = (time.monotonic() - self._copilot_audio_at) < 0.6
            hearing = fresh and self._copilot_audio_rms > 80   # quiet-room floor
            if hearing:
                label = f"✦  COPILOT  ·  🔊 HEARING…  ·  {f9} to answer"
            elif self._copilot_audio_at:
                label = f"✦  COPILOT  ·  ● LISTENING (silence)  ·  {f9}"
            else:
                label = f"✦  COPILOT  ·  ● LISTENING (no audio yet)  ·  {f9}"
        else:
            label = f"✦  COPILOT  ·  {st}"
        self._manuscript_lbl.config(text=label)

    def _build_copilot_pane(self):
        """Live-transcript pane shown above the answer card during copilot mode.
        Reuses row 0 of the viewport grid (where the prev card normally sits)."""
        if self._copilot_pane is not None:
            return
        pane = tk.Frame(self._vp, bg=C["card_dim"])
        hdr = tk.Frame(pane, bg=C["card_dim"])
        hdr.pack(fill="x", padx=12, pady=(8, 2))
        tk.Label(hdr, text="◉  LIVE TRANSCRIPT", bg=C["card_dim"],
                 fg=C["primary"], font=(LABEL, 7, "bold")).pack(side="left")
        # Hint doubles as the live-words indicator while editing the question.
        self._copilot_tr_hint = tk.Label(
            hdr, text=self._COPILOT_TR_HINT, bg=C["card_dim"],
            fg=C["muted"], font=(LABEL, 7))
        self._copilot_tr_hint.pack(side="right")
        txt = tk.Text(pane, height=6, bg=C["card_dim"], fg=C["on_sv"],
                      relief="flat", bd=0, state="disabled", wrap="word",
                      cursor="arrow", font=(SANS, max(8, self.font_size - 1)),
                      padx=12, pady=(0), spacing3=3, insertwidth=0,
                      highlightthickness=0)
        txt.pack(fill="both", expand=True, padx=2, pady=(0, 8))
        txt.tag_configure("tr_line", foreground=C["on_sv"])
        txt.tag_configure("tr_new",  foreground=C["on_s"])
        txt.tag_configure("tr_partial", foreground=C["primary"], font=(SANS,
                          max(8, self.font_size - 1), "italic"))
        # Click a word in the pending question to correct it before sending.
        txt.bind("<Button-1>", self._copilot_tr_click)
        self._copilot_pane    = pane
        self._copilot_tr_text = txt

    def _copilot_show_pane(self, show):
        self._build_copilot_pane()
        if show:
            # Row 0 keeps weight 0 (its default) so the transcript stays a fixed
            # ~6-line band and the answer card in row 1 (weight 1) takes the rest.
            self._copilot_pane.grid(row=0, column=0, sticky="nsew", pady=(0, 4))
        else:
            self._copilot_pane.grid_remove()

    def _copilot_clear_transcript(self):
        self._copilot_lines   = []
        self._copilot_partial = ""
        self._copilot_render_transcript()

    def _copilot_set_placeholder(self):
        self._copilot_render_transcript()

    def _copilot_render_transcript(self):
        """Render the transcript pane: finalized lines + the live partial line.
        Falls back to a state-aware placeholder when nothing has been heard yet."""
        txt = self._copilot_tr_text
        if txt is None or self._copilot_editing:
            return            # never repaint over an in-progress question edit
        txt.config(state="normal")
        txt.delete("1.0", "end")
        if not self._copilot_lines and not self._copilot_partial:
            st = self._copilot_status
            if st == "listening":
                msg = "Listening… speech appears here as you speak."
            elif st.startswith("error"):
                msg = "⚠  " + st[8:]
            else:
                msg = ("⏳  Loading the speech model — first run downloads it, this "
                       "can take a minute. Transcript starts once it's ready.")
            txt.insert("end", msg + "\n", "tr_line")
        else:
            for ln in self._copilot_lines[-10:]:
                txt.insert("end", "•  " + ln + "\n", "tr_new")
            if self._copilot_partial:
                txt.insert("end", "▶  " + self._copilot_partial + "…", "tr_partial")
        txt.see("end")
        txt.config(state="disabled")

    def _copilot_on_utterance(self, text):
        """A finalized sentence → commit it as a transcript line, clear the partial."""
        if not self._copilot_active:
            return
        self._copilot_lines.append(text)
        self._copilot_lines = self._copilot_lines[-30:]
        self._copilot_partial = ""
        if self._copilot_editing:
            # Approach A: while you edit, new speech lands at the END of the edit
            # buffer without disturbing your caret — so the tail stays editable too.
            self._copilot_edit_append(text)
        else:
            self._copilot_render_transcript()

    def _copilot_on_partial(self, text):
        """Live partial words (updates many times/sec) → refresh the partial line."""
        if not self._copilot_active or not text:
            return
        self._copilot_partial = text
        if self._copilot_editing:
            # Don't inject the volatile partial into the editable text — show it as a
            # dim live indicator in the pane hint instead.
            self._copilot_tr_set_hint(
                "🔊 " + (text[:42] + "…" if len(text) > 42 else text))
        else:
            self._copilot_render_transcript()

    # ── editable question panel (click a word → fix → Enter sends) ─────────────
    def _copilot_tr_set_hint(self, text=None):
        if self._copilot_tr_hint is not None:
            self._copilot_tr_hint.config(
                text=self._COPILOT_TR_HINT if text is None else text)

    def _copilot_tr_click(self, event):
        """Single click in the transcript pane → edit the pending question.
        Only while listening/idle (never mid-answer), and only if there's a pending
        question to send. A disabled tk.Text still delivers <Button-1>."""
        if (not self._copilot_active or self._copilot_editing
                or self._copilot is None
                or self._copilot_status not in ("listening", "idle")):
            return
        lines = self._copilot.pending_lines()
        if not lines:
            return                       # nothing pending — nothing to edit/send
        self._copilot_enter_edit(lines, event)
        return "break"

    def _copilot_enter_edit(self, lines, event):
        self._copilot_editing = True
        txt = self._copilot_tr_text
        # insertbackground = caret colour; default is black → invisible on the dark
        # pane, so force a bright near-white caret while editing.
        txt.config(state="normal", insertwidth=2, cursor="xterm",
                   insertbackground=C["on_s"])
        txt.delete("1.0", "end")
        txt.insert("end", "\n".join(lines))     # one utterance per line
        try:                                     # caret near the click (tk clamps)
            txt.mark_set("insert", txt.index(f"@{event.x},{event.y}"))
        except tk.TclError:
            txt.mark_set("insert", "end")
        txt.focus_set()
        txt.see("insert")
        # Instance bindings fire before the class binding, so returning "break"
        # both sends and suppresses the newline the Text would otherwise insert.
        txt.bind("<Return>",   self._copilot_commit_edit)
        txt.bind("<KP_Enter>", self._copilot_commit_edit)
        txt.bind("<Escape>",   self._copilot_cancel_edit)
        self._copilot_tr_set_hint("✎ editing — Enter sends · Esc cancels")
        self._copilot_update_header()

    def _copilot_edit_append(self, text):
        """Append a finalized utterance to the end of the edit buffer, keeping the
        user's caret and viewport put (Approach A)."""
        txt = self._copilot_tr_text
        saved   = txt.index("insert")
        at_tail = txt.compare("insert", ">=", "end-1c")
        txt.insert("end", "\n" + text)
        txt.mark_set("insert", saved)            # don't let the append drag the caret
        if at_tail:
            self._copilot_tr_set_hint("▼ new speech added below")
        else:
            txt.see("insert")                    # stay where they're editing

    def _copilot_commit_edit(self, event=None):
        """Enter → send exactly what's in the box (collapsing it to one question),
        clearing pending so mid-edit utterances aren't double-counted."""
        if not self._copilot_editing:
            return "break"
        raw = self._copilot_tr_text.get("1.0", "end-1c")
        question = " ".join(raw.split())
        self._copilot_exit_edit()
        if question and self._copilot is not None:
            self._copilot.trigger_with(question)
        return "break"

    def _copilot_cancel_edit(self, event=None):
        """Esc → discard the edit, restore the live transcript view."""
        if not self._copilot_editing:
            return "break"
        self._copilot_exit_edit()
        self._copilot_render_transcript()
        return "break"

    def _copilot_exit_edit(self):
        self._copilot_editing = False
        txt = self._copilot_tr_text
        for seq in ("<Return>", "<KP_Enter>", "<Escape>"):
            txt.unbind(seq)
        txt.config(insertwidth=0, cursor="arrow", state="disabled")
        self._copilot_tr_set_hint(None)
        self.root.focus_set()            # hand Enter back to the global trigger
        self._copilot_update_header()

    def _copilot_render(self):
        """Paint the copilot view into the active card (idle / transcript state)."""
        self._prev_card.grid_remove()
        self._next_card.grid_remove()
        self._copilot_update_header()
        # The live transcript lives in its own pane above; self.text is the ANSWER
        # area. When no answer has streamed yet, show a short hint here.
        self.text.config(state="normal")
        self.text.delete("1.0", "end")
        self.text.insert("end", "✦  ANSWER\n", "prompt_header")
        if self._copilot_device:
            self._insert_rich(
                f"Capturing from: **{self._copilot_device}**", "body")
        self.text.insert(
            "end",
            "\nWatch the live transcript above. When you hear a question, press  "
            "Enter  — the answer streams in here, invisible to screen capture.",
            "body")
        self.text.config(state="disabled")

    def _register_copilot_hotkey(self):
        # When the overlay HAS focus: plain Enter = answer, F10 = new conversation.
        self.root.bind("<Return>", lambda e: self._copilot_trigger())
        self.root.bind("<F10>",    lambda e: self._copilot_reset())
        # Global (overlay NOT focused, e.g. meeting window in front): use Ctrl+Enter
        # so it can't misfire on every plain Enter you type elsewhere. (Fn is
        # firmware-level and invisible to software, so Fn+Enter can't be hooked.)
        self._copilot_hotkey_handle = None
        try:
            import keyboard
            keyboard.add_hotkey("ctrl+enter", lambda: self.root.after(0, self._copilot_trigger))
            keyboard.add_hotkey("f10",        lambda: self.root.after(0, self._copilot_reset))
            self._copilot_hotkey = True
        except Exception as e:                       # noqa: BLE001
            self._copilot_hotkey = False
            print(f"[Copilot] global Ctrl+Enter/F10 hotkeys unavailable "
                  f"({type(e).__name__}: {e}). Plain Enter still works when the "
                  f"overlay is focused.")

    def _unregister_copilot_hotkey(self):
        self.root.unbind("<Return>")
        self.root.unbind("<F10>")
        if self._copilot_hotkey:
            # unhook_all() removes our f9 + f10 hotkeys AND tears down keyboard's
            # global low-level hook + listener thread, so the global keyboard hook
            # dies with copilot mode rather than only when the process exits.
            try:
                import keyboard
                keyboard.unhook_all()
            except Exception:                        # noqa: BLE001
                pass
            self._copilot_hotkey = False
            self._copilot_hotkey_handle = None

    # ── LIVE AI ANSWERS (client audio -> Gemini / Groq / NVIDIA, shown in the notes card) ──
    # live_answer.LiveAnswerEngine listens to what the PC PLAYS (the client side
    # of the call, never the mic), cuts the client's turns on pauses, and streams
    # an answer from the API. The answer is painted into a panel at the top of
    # the normal notes card (not the copilot view) and mirrored to the phone on
    # overlay/ai_state. The phone's Control Panel turns it on and off and sends
    # the pre-meeting context. Engine callbacks arrive on worker threads and are
    # marshalled onto the tk thread by _ai_emit.

    def _ai_cfg(self, reload=False):
        if self._ai_cfg_cache is None or reload:
            try:
                import ai_config
                cfg = ai_config.load()
                cfg["ctx_hash"] = ai_config.context_hash(cfg["context"])
            except Exception as e:                   # noqa: BLE001
                print(f"[AI] settings unavailable: {type(e).__name__}: {e}")
                cfg = {"provider": "gemini", "keys": {"gemini": ""}, "key_source": {},
                       "models": {"gemini": ""}, "context": "", "ctx_hash": ""}
            self._ai_cfg_cache = cfg
        return self._ai_cfg_cache

    def _ai_active_config(self):
        """(provider, base_url, model, key) - called on the engine's threads."""
        import ai_config
        return ai_config.active(self._ai_cfg())

    def _ai_context_snapshot(self):
        """(meeting context, current notes) - called on the engine's threads."""
        return self._ai_cfg().get("context", ""), "\n---\n".join(list(self.slides))

    # ── on / off ──

    def _ai_set(self, on):
        if on and self._ai_on and self._ai_engine is not None and self._ai_engine.running:
            self._ai_publish()                       # already running: just re-confirm
            return
        if self._ai_engine is not None:
            self._ai_engine.stop()
            self._ai_engine = None
        self._ai_question = self._ai_answer = self._ai_heard = ""
        self._ai_pending_q = self._ai_error = self._ai_detail = ""
        self._ai_listen_err = self._ai_note = ""
        self._ai_speaking = False
        self._ai_edit_turn = -1
        self._ai_turn = self._ai_shown = 0
        if on:
            if self._copilot_active:
                self._stop_copilot()                 # one AI at a time
            self._ai_on, self._ai_state = True, "loading"
            cfg = self._ai_cfg(reload=True)
            try:
                from live_answer import LiveAnswerEngine, make_logger
                if self._ai_log_fn is None:
                    self._ai_log_fn = make_logger(_app_dir())
                if not self._ai_active_config()[3]:
                    self._ai_error = "No API key - open ⚙ settings → AI ANSWERS"
                self._ai_log_fn(f"AI on - {cfg.get('provider')} / "
                                f"{cfg.get('models', {}).get(cfg.get('provider'), '')}")
                self._ai_engine = LiveAnswerEngine(_app_dir(), self._ai_active_config,
                                                   self._ai_context_snapshot, self._ai_emit,
                                                   log=self._ai_log_fn)
                self._ai_engine.set_mode(cfg.get("auto", False), cfg.get("gap", 4.0))
                self._ai_engine.start()
            except Exception as e:                   # noqa: BLE001
                self._ai_state = "error"
                self._ai_error = f"AI module missing from this build ({type(e).__name__})"
                print(f"[AI] start failed: {type(e).__name__}: {e}")
        else:
            self._ai_on, self._ai_state = False, "off"
            if self._ai_log_fn is not None:
                self._ai_log_fn("AI off")
        self._ai_schedule_paint()
        self._ai_publish()

    def _ai_reset(self):
        """New conversation: forget earlier Q/A and clear the panel."""
        if self._ai_engine is not None:
            self._ai_engine.reset()
        self._ai_question = self._ai_answer = self._ai_pending_q = self._ai_error = ""
        self._ai_note = ""
        self._ai_shown = self._ai_turn       # answers of earlier turns are void
        if self._ai_on and self._ai_state in ("thinking", "answering"):
            self._ai_state = "listening"
        self._ai_schedule_paint()
        self._ai_publish()

    def _ai_dismiss(self):
        """Hide the current answer (the conversation memory is kept)."""
        self._ai_question = self._ai_answer = self._ai_error = ""
        self._ai_schedule_paint()
        self._ai_publish()

    def _ai_edit(self, text, turn=None):
        """Phone edited the answer on screen. Ignored when a newer answer has
        already replaced the one that was being edited."""
        if not self._ai_on or (turn is not None and turn != self._ai_shown):
            return
        self._ai_answer = text[:6000]
        self._ai_edit_turn = self._ai_shown
        if self._ai_engine is not None and self._ai_question:
            self._ai_engine.set_answer(self._ai_question, self._ai_answer)
        self._ai_schedule_paint()
        self._ai_publish()

    def _ai_set_mode(self, auto, gap=None):
        """Phone: manual (Answer now only) or auto after a `gap`-second pause."""
        try:
            import ai_config
            ai_config.save(auto=auto, gap=gap)
        except Exception as e:                       # noqa: BLE001
            print(f"[AI] mode not saved: {type(e).__name__}: {e}")
        cfg = self._ai_cfg(reload=True)
        if self._ai_engine is not None:
            self._ai_engine.set_mode(cfg.get("auto", False), cfg.get("gap", 4.0))
        self._ai_schedule_paint()
        self._ai_publish()

    def _ai_set_context(self, text):
        try:
            import ai_config
            ai_config.save(context=text)
        except Exception as e:                       # noqa: BLE001
            print(f"[AI] context not saved: {type(e).__name__}: {e}")
            return
        self._ai_cfg(reload=True)
        print(f"[AI] meeting context updated ({len(text)} chars)")
        self._ai_schedule_paint()
        self._ai_publish()

    # ── engine events ──

    def _ai_emit(self, event, **data):
        """Engine worker threads -> tk thread."""
        try:
            self.root.after(0, lambda: self._ai_on_event(event, data))
        except (RuntimeError, tk.TclError):
            pass                                     # window already gone

    def _ai_on_event(self, event, d):
        if not self._ai_on:
            return
        if event == "status":
            st = d.get("state", "")
            if st == "error":
                self._ai_state, self._ai_error = "error", str(d.get("detail", ""))
                self._ai_listen_err = self._ai_error
            else:
                self._ai_state, self._ai_detail = st, str(d.get("detail", ""))
        elif event == "heard":
            self._ai_heard = " ".join(x for x in (d.get("pending"), d.get("partial")) if x)
            self._ai_speaking = bool(d.get("partial"))
        elif event == "turn":
            # The previous answer stays on screen until a newer one has text:
            # a turn that needs no reply ([skip]) then never blanks the panel.
            self._ai_turn = d.get("turn", 0)
            self._ai_pending_q = str(d.get("question", ""))
            self._ai_state, self._ai_error, self._ai_note = "thinking", "", ""
            self._ai_think_t0 = time.monotonic()
            self.root.after(500, self._ai_think_tick)
        elif event == "token":
            t = d.get("turn", 0)
            if t >= self._ai_shown and t != self._ai_edit_turn:
                # an older answer never overwrites a newer one, and the rest of a
                # stream never overwrites what was edited on the phone; a NEW
                # answer replaces the edited text as usual
                self._ai_shown = t
                self._ai_question = str(d.get("question", ""))
                self._ai_answer = str(d.get("text", ""))
                if t == self._ai_turn:
                    self._ai_pending_q = ""
                    self._ai_state = "answering"
        elif event == "done":
            t = d.get("turn", 0)
            skipped = bool(d.get("skipped"))
            if t == self._ai_edit_turn and self._ai_engine is not None:
                self._ai_engine.set_answer(str(d.get("question", "")), self._ai_answer)
            elif not skipped and t >= self._ai_shown:
                self._ai_shown = t
                self._ai_question = str(d.get("question", ""))
                self._ai_answer = str(d.get("answer", ""))
            if t == self._ai_turn:
                self._ai_pending_q = ""
                self._ai_state = "listening"
                self._ai_note = ("no reply needed · ↻ to force" if skipped
                                 else f"{d.get('ms', 0) / 1000:.1f}s")
        elif event == "error":
            if d.get("turn") in (None, self._ai_turn):
                self._ai_error = str(d.get("message", ""))
                self._ai_pending_q = ""
                if self._ai_state in ("thinking", "answering"):
                    self._ai_state = "listening"
        elif event == "ready":
            if d.get("error") and not self._ai_error:
                self._ai_error = str(d.get("error"))
            elif d.get("ms") and not self._ai_note and not self._ai_answer:
                self._ai_note = f"{d['ms'] / 1000:.1f}s"     # switch-on test question
        if self._ai_state == "listening" and self._ai_engine is not None \
                and not self._ai_engine.running:
            self._ai_state = "error"
        self._ai_schedule_paint()
        self._ai_publish()

    def _ai_think_tick(self):
        """Repaint the elapsed time while waiting for the first word."""
        if self._ai_on and self._ai_state == "thinking":
            self._ai_schedule_paint()
            try:
                self.root.after(500, self._ai_think_tick)
            except (RuntimeError, tk.TclError):
                pass

    # ── panel in the notes card ──

    def _ai_build_panel(self, inner):
        bg = C["prompt"]
        panel = tk.Frame(inner, bg=bg, highlightthickness=1,
                         highlightbackground=C["outline"], highlightcolor=C["outline"])
        hdr = tk.Frame(panel, bg=bg)
        hdr.pack(fill="x", padx=(10, 4), pady=(5, 0))
        self._ai_hdr = tk.Label(hdr, text="", bg=bg, fg=C["gold"],
                                font=(LABEL, 7, "bold"), anchor="w")
        self._ai_hdr.pack(side="left", fill="x", expand=True)
        for sym, cmd in (("✕", self._ai_dismiss),
                         ("↻", lambda: self._ai_engine and self._ai_engine.answer_now())):
            b = tk.Label(hdr, text=sym, bg=bg, fg=C["muted"], font=(SANS, 9, "bold"),
                         cursor="hand2", padx=5)
            b.pack(side="right")
            b.bind("<Button-1>", lambda e, c=cmd: c())
            b.bind("<Enter>", lambda e, w=b: w.config(fg=C["on_s"]))
            b.bind("<Leave>", lambda e, w=b: w.config(fg=C["muted"]))
        self._ai_text = tk.Text(
            panel, height=2, bg=bg, fg=C["on_s"], relief="flat", bd=0,
            state="disabled", wrap="word", cursor="arrow", padx=10, pady=4,
            spacing2=3, spacing3=2, highlightthickness=0, insertwidth=0,
            selectbackground=C["outline"])
        self._ai_text.pack(fill="both", expand=True, pady=(0, 6))
        # mouse-wheel scrolling of a long answer: report the new view to the phone
        self._ai_text.bind("<MouseWheel>",
                           lambda e: self.root.after(30, self._ai_view_changed), add="+")
        self._ai_panel = panel
        self._ai_apply_font()
        panel.grid(row=1, column=0, sticky="nsew", padx=(10, 10), pady=(0, 8))
        panel.grid_remove()

    def _ai_apply_font(self):
        t = getattr(self, "_ai_text", None)
        if t is None:
            return
        fs = self.font_size
        t.config(font=(SANS, fs + 1))
        t.tag_configure("ai_q", font=(SERIF, max(8, fs - 1), "italic"),
                        foreground=C["on_sv"], spacing3=5)
        t.tag_configure("ai_body", font=(SANS, fs + 1), foreground=C["on_s"])
        t.tag_configure("ai_bullet", font=(SANS, fs + 1), foreground=C["on_s"],
                        lmargin1=8, lmargin2=26)
        t.tag_configure("ai_bold", font=(SANS, fs + 1, "bold"), foreground=C["gold"])
        t.tag_configure("ai_hint", font=(SANS, max(8, fs - 2), "italic"),
                        foreground=C["muted"])
        t.tag_configure("ai_heard", font=(SANS, max(8, fs - 2), "italic"),
                        foreground=C["primary"], spacing1=4)
        self._ai_schedule_paint()

    def _ai_schedule_paint(self):
        if self._ai_paint_after is None:
            try:
                self._ai_paint_after = self.root.after(60, self._ai_paint)
            except (RuntimeError, tk.TclError):
                pass

    def _ai_header_text(self):
        cfg = self._ai_cfg()
        prov = str(cfg.get("provider", "")).upper()
        if self._ai_error:
            err = self._ai_error if len(self._ai_error) <= 80 else self._ai_error[:77] + "…"
            return f"✦  AI  ·  ⚠ {err}"
        st = self._ai_state
        if st == "error":
            why = self._ai_listen_err or "toggle AI off and on"
            why = why if len(why) <= 60 else why[:57] + "…"
            return f"✦  AI  ·  ⚠ NOT LISTENING: {why}  ·  typed questions still work"
        label = {
            "loading":     "⏳ LOADING SPEECH MODEL…",
            "downloading": f"⬇ DOWNLOADING SPEECH MODEL {self._ai_detail}%",
            "listening":   "● LISTENING TO THE CLIENT",
            "thinking":    f"✦ THINKING… {max(0, time.monotonic() - self._ai_think_t0):.0f}s",
            "answering":   "✦ ANSWERING…",
        }.get(st, st.upper())
        if self._ai_edit_turn == self._ai_shown and self._ai_answer and \
                st in ("listening", "answering"):
            label = "✎ EDITED ON PHONE" + ("" if st == "listening" else "  ·  " + label)
        if st == "listening":
            auto = cfg.get("auto")
            mode = f"AUTO {cfg.get('gap', 4.0):g}s" if auto else "MANUAL"
            if self._ai_speaking:
                label = "🔊 CLIENT SPEAKING…"
            elif self._ai_heard and not auto:
                label = f"● {len(self._ai_heard.split())} WORDS HEARD · ↻ TO ANSWER"
            elif self._ai_note:
                label += "  ·  " + (self._ai_note.upper() if "reply" in self._ai_note
                                    else f"FIRST WORD IN {self._ai_note}")
            label += f"  ·  {mode}"
        return f"✦  AI  ·  {label}  ·  {prov}"

    def _ai_insert_answer(self, text):
        t = self._ai_text
        blank = False
        first = True
        for raw in text.strip().split("\n"):
            line = raw.rstrip()
            if not line.strip():
                blank = True
                continue
            if not first:
                t.insert("end", "\n\n" if blank and not line.lstrip().startswith(("-", "*", "•"))
                         else "\n")
            first, blank = False, False
            tag = "ai_body"
            m = re.match(r"^\s*[-*•]\s+(.*)$", line)
            if m:
                line, tag = "•  " + m.group(1), "ai_bullet"
            line = re.sub(r"^#+\s*", "", line)
            for part in re.split(r"(\*\*[^*]+\*\*)", line):
                if len(part) > 4 and part.startswith("**") and part.endswith("**"):
                    t.insert("end", part[2:-2], (tag, "ai_bold"))
                elif part:
                    t.insert("end", part.replace("**", ""), tag)

    def _ai_paint(self):
        self._ai_paint_after = None
        self._ai_update_button()
        panel = getattr(self, "_ai_panel", None)
        if panel is None:
            return
        self._ai_layout(self._ai_on)
        if not self._ai_on:
            return
        self._ai_hdr.config(text=self._ai_header_text(),
                            fg=C["red"] if self._ai_error else C["gold"])
        t = self._ai_text
        keep_top = t.yview()[0] if (self._ai_answer and
                                    self._ai_view_turn == self._ai_shown) else 0.0
        self._ai_view_turn = self._ai_shown if self._ai_answer else -1
        t.config(state="normal")
        t.delete("1.0", "end")
        # The overlay shows the answer only. The client's question and their
        # live words still go to the phone (see _ai_payload); the header line
        # says when the client is speaking / the AI is thinking.
        if self._ai_answer:
            self._ai_insert_answer(self._ai_answer)
        else:
            auto = self._ai_cfg().get("auto")
            hint = (("The answer appears here when the client pauses."
                     if auto else "Press ↻ here or Answer now on the phone to answer "
                                  "what the client said.")
                    if self._ai_state in ("listening", "loading", "downloading",
                                          "thinking", "answering")
                    else "Toggle AI off and on to retry.")
            t.insert("end", hint, "ai_hint")
        t.config(height=1, state="disabled")   # the panel fills the card; height is a minimum
        t.update_idletasks()
        if keep_top:
            t.yview_moveto(keep_top)     # a repaint of the same answer keeps your scroll
        self._ai_view_changed()

    def _ai_layout(self, full):
        """AI on: the answer takes the whole notes card (notes, prev / next
        previews hidden). AI off: the notes come back exactly as they were."""
        if full == self._ai_full:
            if full:                                  # render_slide() may have re-shown them
                self._prev_card.grid_remove()
                self._next_card.grid_remove()
            return
        self._ai_full = full
        inner, panel = self._card_inner, self._ai_panel
        if full:
            inner.grid_rowconfigure(1, weight=1)
            inner.grid_rowconfigure(2, weight=0)
            self.text.grid_remove()
            self._prev_card.grid_remove()
            self._next_card.grid_remove()
            self._manuscript_lbl.config(text="✦  AI ANSWER")
            panel.grid()
        else:
            panel.grid_remove()
            inner.grid_rowconfigure(1, weight=0)
            inner.grid_rowconfigure(2, weight=1)
            self.text.grid()
            self.render_slide()                       # prev / next cards + label

    def _ai_view_changed(self):
        """Tell the phone which part of the answer the overlay is showing."""
        t = getattr(self, "_ai_text", None)
        if t is None:
            return
        try:
            top, bot = t.yview()
        except tk.TclError:
            return
        view = (round(top, 3), round(bot, 3)) if self._ai_answer else (0.0, 1.0)
        if view != self._ai_view:
            self._ai_view = view
            self._ai_publish()

    def _ai_scroll(self, data):
        """Phone: move the overlay's answer view. `delta` = pages (±1),
        `center` = fraction of the answer to centre on, `to` = top fraction."""
        t = getattr(self, "_ai_text", None)
        if t is None or not self._ai_answer:
            return
        top, bot = t.yview()
        span = max(0.01, bot - top)
        delta, center, to = data.get("delta"), data.get("center"), data.get("to")
        if isinstance(delta, (int, float)) and delta:
            new = top + float(delta) * span * 0.85      # keep a line of overlap
        elif isinstance(center, (int, float)):
            new = float(center) - span / 2
        elif isinstance(to, (int, float)):
            new = float(to)
        else:
            return
        t.yview_moveto(max(0.0, min(1.0 - span, new)))
        self._ai_view_changed()

    def _ai_update_button(self):
        b = getattr(self, "_ai_btn", None)
        if b is None:
            return
        if self._ai_on:
            b.config(text="✦  AI ON", bg=C["gold"], fg=C["bg"])
        else:
            b.config(text="✦  AI", bg=C["card_act"], fg=C["on_sv"])

    # ── mirror to the phone (overlay/ai_state) ──

    def _ai_payload(self):
        cfg = self._ai_cfg()
        p = cfg.get("provider", "gemini")
        on = self._ai_on
        return {
            "on":       on,
            "state":    self._ai_state if on else "off",
            "detail":   str(self._ai_detail)[:120] if on else "",
            "error":    (self._ai_error or self._ai_listen_err)[:300] if on else "",
            "question": self._ai_question[:2000] if on else "",
            "answer":   self._ai_answer[:6000] if on else "",
            "heard":    (self._ai_pending_q or self._ai_heard)[-600:] if on else "",
            "speaking": bool(self._ai_speaking) if on else False,
            "view":     list(self._ai_view) if on else [0.0, 1.0],
            "turn":     self._ai_shown if on else 0,
            "edited":   bool(on and self._ai_edit_turn == self._ai_shown and self._ai_answer),
            "auto":     bool(cfg.get("auto", False)),
            "gap":      cfg.get("gap", 4.0),
            "note":     self._ai_note if on else "",
            "provider": p,
            "model":    (cfg.get("models") or {}).get(p, ""),
            "has_key":  bool((cfg.get("keys") or {}).get(p)),
            "ctx_hash": cfg.get("ctx_hash", ""),
            "ctx_len":  len(cfg.get("context", "")),
            "ts":       time.time(),
        }

    def _ai_publish(self):
        if not self._sync_mode:
            return
        payload = self._ai_payload()
        with self._ai_pub_lock:
            self._ai_pub_pending = payload
            if self._ai_pub_busy:
                return
            self._ai_pub_busy = True
        threading.Thread(target=self._ai_pub_writer, name="ai-publish", daemon=True).start()

    def _ai_pub_writer(self):
        """Single writer that always sends the newest state: a streamed answer
        becomes a few writes a second, not one per token."""
        while True:
            with self._ai_pub_lock:
                payload, self._ai_pub_pending = self._ai_pub_pending, None
                if payload is None:
                    self._ai_pub_busy = False
                    return
            try:
                if self._sync_mode == "firebase" and self._firebase_url:
                    r = self._fb_session().put(f"{self._firebase_url}/overlay/ai_state.json",
                                               data=json.dumps(payload), timeout=10)
                    if not r.ok:
                        print(f"[AI] state push failed: HTTP {r.status_code}")
                if self._ws_loop and self._ws_clients:
                    msg = json.dumps({"type": "ai_state", **payload})
                    self._ws_loop.call_soon_threadsafe(self._ws_broadcast, msg)
            except Exception as e:                   # noqa: BLE001
                print(f"[AI] state push failed: {type(e).__name__}: {e}")
            time.sleep(0.25)

    def _ai_heartbeat(self):
        """Lets the phone tell 'overlay closed' from 'overlay idle'."""
        try:
            self._ai_publish()
        finally:
            try:
                self.root.after(15000, self._ai_heartbeat)
            except (RuntimeError, tk.TclError):
                pass

    # ── settings popup section ──

    def _ai_build_settings(self, win, _lbl, refit):
        bg = C["prompt"]
        tk.Label(win, text="AI ANSWERS  ·  client audio → API", **_lbl).pack(
            anchor="w", padx=14, pady=(8, 0))
        try:
            import ai_config
            from live_answer import LLMError, list_models
        except Exception as e:                       # noqa: BLE001
            tk.Label(win, text=f"AI module missing ({type(e).__name__})", bg=bg,
                     fg=C["red"], font=(LABEL, 7)).pack(anchor="w", padx=14)
            return
        cfg = self._ai_cfg(reload=True)
        sel = {"p": cfg["provider"]}
        entry_kw = dict(bg=C["card_dim"], fg=C["on_s"], insertbackground=C["on_s"],
                        relief="flat", font=(SANS, 9), bd=4)
        _mb = dict(bd=0, font=(LABEL, 7, "bold"), cursor="hand2",
                   relief="flat", padx=8, pady=4)

        prov_row = tk.Frame(win, bg=bg)
        prov_row.pack(fill="x", padx=14, pady=(4, 4))
        key_lbl = tk.Label(win, text="", wraplength=230, justify="left", **_lbl)
        key_lbl.pack(anchor="w", padx=14)
        key_e = tk.Entry(win, show="•", **entry_kw)
        key_e.pack(fill="x", padx=14, pady=(2, 4))
        tk.Label(win, text="Model", **_lbl).pack(anchor="w", padx=14)
        model_e = tk.Entry(win, **entry_kw)
        model_e.pack(fill="x", padx=14, pady=(2, 4))
        btn_row = tk.Frame(win, bg=bg)
        btn_row.pack(fill="x", padx=14, pady=(2, 0))
        status = tk.Label(win, text="", bg=bg, fg=C["on_sv"], font=(LABEL, 7),
                          anchor="w", justify="left", wraplength=230)
        status.pack(fill="x", padx=14, pady=(4, 0))

        def say(text, color=C["on_sv"]):
            if status.winfo_exists():
                status.config(text=text, fg=color)
                refit()

        def show(p):
            sel["p"] = p
            for name, b in btns.items():
                b.config(bg=C["gold"] if name == p else C["outline"],
                         fg=C["bg"] if name == p else C["on_sv"])
            c = self._ai_cfg()
            info = ai_config.PROVIDERS[p]
            src = (c.get("key_source") or {}).get(p, "")
            key = (c.get("keys") or {}).get(p, "")
            if src == "saved":
                note = f"saved {ai_config.mask_key(key)} · type to replace"
            elif src == "env":
                note = "from .env · type to save one here"
            else:
                note = f"not set · {info['key_hint']}"
            key_lbl.config(text=f"{info['label']} API key  ({note})")
            key_e.delete(0, "end")
            model_e.delete(0, "end")
            model_e.insert(0, (c.get("models") or {}).get(p) or info["model"])
            say("")

        def save():
            p = sel["p"]
            try:
                ai_config.save(provider=p, key=key_e.get().strip() or None,
                               model=model_e.get())
            except Exception as e:                   # noqa: BLE001
                say(f"✗ Could not save: {type(e).__name__}: {e}", C["red"])
                return
            self._ai_cfg(reload=True)
            show(p)
            if not self._ai_cfg()["keys"].get(p):
                say("Saved, but no API key for this provider yet.", C["yellow"])
            else:
                say(f"Saved ✓  {ai_config.PROVIDERS[p]['label']} is used from the next answer.",
                    C["green"])
                if self._ai_error.startswith("No API key"):
                    self._ai_error = ""
            self._ai_schedule_paint()
            self._ai_publish()

        def forget():
            p = sel["p"]
            ai_config.save(provider=p, clear_key=True)
            self._ai_cfg(reload=True)
            show(p)
            say("Saved key removed.", C["on_sv"])
            self._ai_publish()

        def test():
            p = sel["p"]
            info = ai_config.PROVIDERS[p]
            key = key_e.get().strip() or (self._ai_cfg().get("keys") or {}).get(p, "")
            model = model_e.get().strip() or info["model"]
            if not key:
                say("Paste a key first.", C["yellow"])
                return
            say("Testing…")

            def work():
                try:
                    ids = list_models(info["base_url"], key)
                    if model in ids:
                        msg, col = f"✓ Key works · '{model}' is available. Press Save.", C["green"]
                    else:
                        hint = [i for i in ids if any(w in i for w in
                                ("flash", "gpt-oss", "nemotron-3", "llama", "qwen"))
                                and not any(w in i for w in
                                ("safety", "embed", "rerank", "ocr", "parse", "guard"))
                                ][:5] or ids[:5]
                        msg = (f"✓ Key works, but '{model}' is not offered. Try: "
                               + ", ".join(hint))
                        col = C["yellow"]
                except LLMError as e:
                    msg, col = f"✗ {e}", C["red"]
                except Exception as e:               # noqa: BLE001
                    msg, col = f"✗ {type(e).__name__}: {e}", C["red"]
                try:
                    self.root.after(0, lambda: say(msg, col))
                except (RuntimeError, tk.TclError):
                    pass

            threading.Thread(target=work, name="ai-test", daemon=True).start()

        btns = {}
        for name, info in ai_config.PROVIDERS.items():
            b = tk.Button(prov_row, text=info["label"], command=lambda n=name: show(n),
                          bg=C["outline"], fg=C["on_sv"], **_mb)
            b.pack(side="left", padx=(0, 3))
            btns[name] = b
        for text, cmd, primary in (("Save", save, True), ("Test", test, False),
                                   ("Forget key", forget, False)):
            tk.Button(btn_row, text=text, command=cmd,
                      bg=C["primary"] if primary else C["outline"],
                      fg=C["bg"] if primary else C["on_s"], **_mb
                      ).pack(side="left", padx=(0, 4))
        key_e.bind("<Return>", lambda e: save())
        show(sel["p"])

    # ── SETTINGS POPUP ───────────────────────────────────────────────────────

    def _open_settings(self):
        if self._settings_win and self._settings_win.winfo_exists():
            self._settings_win.destroy()
            self._settings_win = None
            return

        win = tk.Toplevel(self.root)
        win.overrideredirect(True)
        win.attributes("-topmost", True)
        win.configure(bg=C["prompt"])
        POP_W = 260

        self.root.update_idletasks()
        bx = self._gear_btn.winfo_rootx()
        by = self._gear_btn.winfo_rooty() + self._gear_btn.winfo_height() + 4
        win.geometry(f"{POP_W}x280+{bx - POP_W + 52}+{by}")
        self._cloak(win)

        _lbl = dict(bg=C["prompt"], fg=C["on_sv"], font=(LABEL, 8))

        # ── OPACITY ──
        tk.Label(win, text="WINDOW OPACITY", **_lbl).pack(
            anchor="w", padx=14, pady=(12, 2))

        op_row = tk.Frame(win, bg=C["prompt"])
        op_row.pack(fill="x", padx=14)
        self._op_label = tk.Label(op_row,
            text=f"{int(self.root.attributes('-alpha')*100)}%", **_lbl)
        self._op_label.pack(side="right")

        tk.Scale(win, from_=0, to=100, resolution=1, orient="horizontal",
                 showvalue=False, bg=C["prompt"], troughcolor=C["outline"],
                 highlightthickness=0, bd=0, sliderrelief="flat",
                 activebackground=C["primary"], command=self._on_opacity
                 ).pack(fill="x", padx=14)

        tk.Frame(win, bg=C["outline"], height=1).pack(fill="x", padx=14, pady=8)

        # ── SYNC MODE ──
        tk.Label(win, text="SYNC MODE", **_lbl).pack(anchor="w", padx=14)

        mode_row = tk.Frame(win, bg=C["prompt"])
        mode_row.pack(fill="x", padx=14, pady=(4, 8))
        sync_slot = tk.Frame(win, bg=C["prompt"])   # mode inputs render here, in place
        sync_slot.pack(fill="x")

        self._mode_var   = tk.StringVar(value=self._sync_mode or "none")
        self._sync_input = None   # will hold the input frame

        def fit_popup():
            if not win.winfo_exists():
                return
            win.update_idletasks()
            needed_h = win.winfo_reqheight() + 10
            win.geometry(f"{POP_W}x{needed_h}+{bx - POP_W + 52}+{by}")

        def set_sync_ui(mode):
            self._mode_var.set(mode)
            # style buttons
            for m, btn in mode_btns.items():
                btn.config(bg=C["primary"] if m == mode else C["outline"],
                           fg=C["bg"]     if m == mode else C["on_sv"])
            # rebuild input area
            if self._sync_input and self._sync_input.winfo_exists():
                self._sync_input.destroy()
            f = tk.Frame(sync_slot, bg=C["prompt"])
            f.pack(fill="x", padx=14, pady=(0, 4))
            self._sync_input = f
            if mode == "firebase":
                tk.Label(f, text="Database URL", **_lbl).pack(anchor="w")
                entry = tk.Entry(f, bg=C["card_dim"], fg=C["on_s"],
                                 insertbackground=C["on_s"],
                                 relief="flat", font=(SANS, 9), bd=4)
                entry.pack(fill="x", pady=(2, 4))
                if self._sync_mode == "firebase" and self._firebase_url:
                    entry.insert(0, self._firebase_url)
                tk.Button(f, text="Connect",
                          command=lambda: self._connect_firebase(
                              entry.get(), win),
                          bg=C["primary"], fg=C["bg"], bd=0,
                          font=(LABEL, 8, "bold"), relief="flat",
                          cursor="hand2", pady=4
                          ).pack(fill="x")
            elif mode == "local":
                tk.Label(f, text="Overlay IP : Port", **_lbl).pack(anchor="w")
                import socket
                try:    default_ip = socket.gethostbyname(socket.gethostname())
                except: default_ip = "127.0.0.1"
                entry = tk.Entry(f, bg=C["card_dim"], fg=C["on_s"],
                                 insertbackground=C["on_s"],
                                 relief="flat", font=(SANS, 9), bd=4)
                entry.insert(0, f"{default_ip}:8765")
                entry.pack(fill="x", pady=(2, 4))
                tk.Button(f, text="Start Server",
                          command=lambda: self._connect_local(
                              entry.get(), win),
                          bg=C["primary"], fg=C["bg"], bd=0,
                          font=(LABEL, 8, "bold"), relief="flat",
                          cursor="hand2", pady=4
                          ).pack(fill="x")
            elif mode == "none":
                if self._sync_mode:
                    tk.Button(f, text="Disconnect",
                              command=lambda: [self.stop_sync(), win.destroy()],
                              bg=C["outline"], fg=C["on_s"], bd=0,
                              font=(LABEL, 8, "bold"), relief="flat",
                              cursor="hand2", pady=4
                              ).pack(fill="x")
            # resize popup
            fit_popup()

        _mb = dict(bd=0, font=(LABEL, 7, "bold"), cursor="hand2",
                   relief="flat", padx=8, pady=4)
        mode_btns = {}
        for mode_val, mode_txt in [("firebase", "☁ Firebase"),
                                    ("local",    "📡 Local"),
                                    ("none",     "✕ Off")]:
            b = tk.Button(mode_row, text=mode_txt,
                          command=lambda m=mode_val: set_sync_ui(m),
                          bg=C["outline"], fg=C["on_sv"], **_mb)
            b.pack(side="left", padx=(0, 3))
            mode_btns[mode_val] = b

        # Highlight current mode button
        cur = self._sync_mode if self._sync_mode else "none"
        mode_btns[cur].config(bg=C["primary"], fg=C["bg"])

        tk.Frame(win, bg=C["outline"], height=1).pack(fill="x", padx=14, pady=(4, 0))

        # ── AI ANSWERS (provider, API key, model) ──
        self._ai_build_settings(win, _lbl, lambda: fit_popup())

        tk.Frame(win, bg=C["outline"], height=1).pack(fill="x", padx=14, pady=(8, 0))

        # ── LOAD FILE ──
        tk.Button(win, text="📂  Load File",
                  command=lambda: [win.destroy(), self.load_file()],
                  bg=C["prompt"], fg=C["on_s"], bd=0,
                  font=(LABEL, 9), activebackground=C["primary"],
                  activeforeground=C["bg"], relief="flat",
                  anchor="w", cursor="hand2", padx=4, pady=8
                  ).pack(fill="x", padx=14)

        def _maybe_close():
            if not win.winfo_exists():
                return
            # Only close if focus has moved completely outside this popup
            fw = win.focus_get()
            if fw is None:
                win.destroy()
            # fw is a widget inside win → user clicked an entry/button, keep open

        fit_popup()
        win.bind("<FocusOut>", lambda e: win.after(200, _maybe_close))
        win.focus_set()
        self._settings_win = win

    def _connect_firebase(self, url, win):
        url = url.strip()
        if not url:
            return
        win.destroy()
        self.start_firebase_sync(url)

    def _connect_local(self, addr, win):
        addr = addr.strip()
        win.destroy()
        port = 8765
        if ":" in addr:
            try:
                port = int(addr.split(":")[-1])
            except ValueError:
                pass
        self.start_local_ws_server(port)
        import socket
        try:    ip = socket.gethostbyname(socket.gethostname())
        except: ip = "127.0.0.1"
        print(f"WebSocket server on {ip}:{port}")

    def _on_opacity(self, val):
        v = int(float(val))
        self.root.attributes("-alpha", v / 100)
        pct = f"{v}%"
        if hasattr(self, "_op_label") and self._op_label.winfo_exists():
            self._op_label.config(text=pct)
        if hasattr(self, "_top_op_label") and self._top_op_label.winfo_exists():
            self._top_op_label.config(text=pct)
        if hasattr(self, "_top_op_scale") and self._top_op_scale.winfo_exists():
            if abs(self._top_op_scale.get() - v) > 1:
                self._top_op_scale.set(v)

    # Alt+D / Alt+I stops: 10% steps down to 20, then finer 5% steps to 0.
    OPACITY_STEPS = (0, 5, 10, 15, 20, 30, 40, 50, 60, 70, 80, 90, 100)

    def _adjust_opacity(self, delta):
        try:
            if hasattr(self, "_top_op_scale") and self._top_op_scale.winfo_exists():
                curr = int(self._top_op_scale.get())
            else:
                curr = int(round(self.root.attributes("-alpha") * 100))
        except Exception:
            curr = 95
        # Next stop in the pressed direction (works from any slider value too).
        if delta < 0:
            new_val = max((s for s in self.OPACITY_STEPS if s < curr), default=0)
        else:
            new_val = min((s for s in self.OPACITY_STEPS if s > curr), default=100)
        self._on_opacity(new_val)
        if hasattr(self, "_breadcrumb") and self._breadcrumb.winfo_exists():
            self._breadcrumb.config(text=f"WINDOW OPACITY: {new_val}%", fg=C["primary"])
            self.root.after(1500, self._update_statusbar)
        print(f"[Opacity] Changed to {new_val}%")

    # ── RESIZE HANDLES ───────────────────────────────────────────────────────

    def _setup_resize_handles(self):
        CORNER, EDGE = 14, 6
        for cursor, kw, d in [
            ("size_ns",    dict(relx=0.5, rely=0,   anchor="n",  relwidth=1.0, height=EDGE),   "n"),
            ("size_ns",    dict(relx=0.5, rely=1.0, anchor="s",  relwidth=1.0, height=EDGE),   "s"),
            ("size_we",    dict(relx=0,   rely=0.5, anchor="w",  width=EDGE,   relheight=1.0), "w"),
            ("size_we",    dict(relx=1.0, rely=0.5, anchor="e",  width=EDGE,   relheight=1.0), "e"),
            ("size_nw_se", dict(relx=0,   rely=0,   anchor="nw", width=CORNER, height=CORNER), "nw"),
            ("size_ne_sw", dict(relx=1.0, rely=0,   anchor="ne", width=CORNER, height=CORNER), "ne"),
            ("size_ne_sw", dict(relx=0,   rely=1.0, anchor="sw", width=CORNER, height=CORNER), "sw"),
            ("size_nw_se", dict(relx=1.0, rely=1.0, anchor="se", width=CORNER, height=CORNER), "se"),
        ]:
            f = tk.Frame(self.root, cursor=cursor, bg=C["bg"])
            f.place(**kw)
            f.bind("<ButtonPress-1>", lambda e, dd=d: self._start_resize(e, dd))
            f.bind("<B1-Motion>",     lambda e, dd=d: self._do_resize(e, dd))

    def _start_resize(self, event, direction):
        self._resize_data = dict(
            start_x=event.x_root, start_y=event.y_root,
            orig_x=self.root.winfo_x(), orig_y=self.root.winfo_y(),
            orig_w=self.root.winfo_width(), orig_h=self.root.winfo_height())

    def _do_resize(self, event, direction):
        if not self._resize_data: return
        d  = self._resize_data
        dx = event.x_root - d["start_x"]
        dy = event.y_root - d["start_y"]
        x, y, w, h = d["orig_x"], d["orig_y"], d["orig_w"], d["orig_h"]
        if   direction == "se": w=max(MIN_W,w+dx);  h=max(MIN_H,h+dy)
        elif direction == "sw": nw=max(MIN_W,w-dx); x+=w-nw; w=nw; h=max(MIN_H,h+dy)
        elif direction == "ne": w=max(MIN_W,w+dx);  nh=max(MIN_H,h-dy); y+=h-nh; h=nh
        elif direction == "nw": nw=max(MIN_W,w-dx); x+=w-nw; w=nw; nh=max(MIN_H,h-dy); y+=h-nh; h=nh
        elif direction == "e":  w=max(MIN_W,w+dx)
        elif direction == "w":  nw=max(MIN_W,w-dx); x+=w-nw; w=nw
        elif direction == "s":  h=max(MIN_H,h+dy)
        elif direction == "n":  nh=max(MIN_H,h-dy); y+=h-nh; h=nh
        self.root.geometry(f"{w}x{h}+{x}+{y}")

    # ── FONT ─────────────────────────────────────────────────────────────────

    def _change_font(self, delta):
        self.font_size = max(8, min(24, self.font_size + delta))
        self._configure_tags()
        self._prev_text.config(font=(SERIF, self.font_size - 2, "italic"))
        self._next_text.config(font=(SANS,  self.font_size - 2))
        self.text.config(font=(SANS, self.font_size))
        self._ai_apply_font()
        # Copilot owns the card — the font/tags already updated live; don't repaint
        # the slide over the streaming answer (same guard as _apply_remote_content).
        if self._copilot_active:
            return
        self.render_slide()

    # ── DRAG ─────────────────────────────────────────────────────────────────

    def _start_drag(self, event):
        self._drag_x = event.x_root - self.root.winfo_x()
        self._drag_y = event.y_root - self.root.winfo_y()
        # Pure-Tk move only: a native WM_NCLBUTTONDOWN/HTCAPTION SendMessage here
        # enters a modal move loop that re-enters Tk callbacks while ctypes has
        # released the GIL -> fatal "PyEval_RestoreThread" crash, no drag.

    def _do_drag(self, event):
        self.root.geometry(
            f"+{event.x_root-self._drag_x}+{event.y_root-self._drag_y}")

    # ── KEY BINDINGS ─────────────────────────────────────────────────────────

    def _bind_keys(self):
        self.root.bind("<Left>",   lambda e: self.navigate(-1))
        self.root.bind("<Right>",  lambda e: self.navigate(1))
        self.root.bind("<Escape>", self._handle_escape)
        self.root.bind("<Control-Shift-Q>", lambda e: self._on_screenshot_hotkey())
        self.root.bind("<Control-Shift-q>", lambda e: self._on_screenshot_hotkey())
        self.root.bind("<F2>", lambda e: self._toggle_readonly())
        self.root.bind("<Control-e>", lambda e: self._toggle_readonly())
        self.root.bind("<Control-E>", lambda e: self._toggle_readonly())

        # Alt+D to decrease opacity, Alt+I to increase opacity (10% step)
        # Also Ctrl+[ to decrease, Ctrl+] to increase
        for seq in (
            "<Alt-d>", "<Alt-D>", "<Alt-Key-d>", "<Alt-Key-D>",
            "<Mod1-d>", "<Mod1-D>", "<Control-bracketleft>",
        ):
            try:
                self.root.bind(seq, lambda e: (self._adjust_opacity(-10), "break")[-1])
                self.root.bind_all(seq, lambda e: (self._adjust_opacity(-10), "break")[-1])
            except Exception:
                pass

        for seq in (
            "<Alt-i>", "<Alt-I>", "<Alt-Key-i>", "<Alt-Key-I>",
            "<Mod1-i>", "<Mod1-I>", "<Control-bracketright>",
        ):
            try:
                self.root.bind(seq, lambda e: (self._adjust_opacity(10), "break")[-1])
                self.root.bind_all(seq, lambda e: (self._adjust_opacity(10), "break")[-1])
            except Exception:
                pass

        def _on_key_any(e):
            is_alt = bool(e.state & 0x20000) or bool(e.state & 0x08)
            if is_alt:
                k = (e.keysym or "").lower()
                if k == "d":
                    self._adjust_opacity(-10)
                    return "break"
                elif k == "i":
                    self._adjust_opacity(10)
                    return "break"

        self.root.bind_all("<KeyPress>", _on_key_any)
        # System-wide opacity hotkeys come from _hotkey_loop (RegisterHotKey);
        # the `keyboard` hook is only a fallback there — binding both here made
        # one keypress fire twice (20% steps).

        # In-app toggle show/hide visibility shortcuts
        for seq in (
            "<Control-grave>",
            "<Control-asciitilde>",
            "<Control-Shift-grave>",
            "<Control-Shift-asciitilde>",
            "<Control-quoteleft>",
            "<Control-Shift-quoteleft>",
            "<Control-h>",
            "<Control-H>",
            "<Control-Shift-h>",
            "<Control-Shift-H>",
        ):
            try:
                self.root.bind(seq, lambda e: self._toggle_visibility())
            except Exception:
                pass

    def _on_screenshot_hotkey(self):
        req_id = f"local_{int(time.time()*1000)}"
        threading.Thread(target=self._capture_and_send_screenshot,
                         args=(req_id,), daemon=True).start()

    def _handle_escape(self, event):
        if self._settings_win and self._settings_win.winfo_exists():
            self._settings_win.destroy()
        elif self._copilot_active:
            self._stop_copilot()
        elif self._logs_visible:
            self._hide_logs()
        else:
            self._quit()

    # ── GLOBAL SHOW/HIDE HOTKEY (Ctrl+Shift+` / Ctrl+` / Ctrl+Shift+H) ───────

    def _register_global_hotkey(self):
        """Register system-wide hotkeys (Ctrl+Shift+`, Ctrl+`, Ctrl+Shift+H, Ctrl+H)
        that toggle the overlay's visibility even when another window is focused.
        Uses Win32 RegisterHotKey via ctypes — no extra dependency, works in both
        Python and the packaged standalone .exe."""
        try:
            self._hotkey_thread = threading.Thread(
                target=self._hotkey_loop, name="global-hotkey", daemon=True)
            self._hotkey_thread.start()
        except Exception as e:               # noqa: BLE001 — never block startup
            print(f"[Hotkey] could not start global hotkey thread: {e}")

    def _hotkey_loop(self):
        from ctypes import wintypes
        user32 = self._user32
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG),
                                       wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype  = ctypes.c_int
        user32.PeekMessageW.argtypes = [ctypes.POINTER(wintypes.MSG),
                                        wintypes.HWND, wintypes.UINT, wintypes.UINT, wintypes.UINT]
        user32.PeekMessageW.restype  = wintypes.BOOL

        # Ensure the worker thread has a Win32 message queue established
        dummy = wintypes.MSG()
        user32.PeekMessageW(ctypes.byref(dummy), None, 0, 0, 0)

        MOD_SHIFT, MOD_CONTROL, MOD_NOREPEAT = 0x0004, 0x0002, 0x4000
        MOD_ALT   = 0x0001
        VK_OEM_3  = 0xC0        # the ` / ~ key (backtick) on a standard keyboard
        VK_H      = 0x48        # H key
        VK_D      = 0x44        # D key
        VK_I      = 0x49        # I key
        VK_OEM_4  = 0xDB        # [ key
        VK_OEM_6  = 0xDD        # ] key
        WM_HOTKEY = 0x0312

        HK_VIS_1   = 0xB1B
        HK_VIS_2   = 0xB1C
        HK_VIS_3   = 0xB1D
        HK_VIS_4   = 0xB1E
        HK_OP_DEC  = 0xB1F
        HK_OP_INC  = 0xB20
        HK_OP_DEC2 = 0xB21
        HK_OP_INC2 = 0xB22
        HK_OP_DEC3 = 0xB23
        HK_OP_INC3 = 0xB24

        candidates = [
            (HK_VIS_1,   MOD_CONTROL | MOD_SHIFT, VK_OEM_3, "Ctrl+Shift+`"),
            (HK_VIS_2,   MOD_CONTROL,             VK_OEM_3, "Ctrl+`"),
            (HK_VIS_3,   MOD_CONTROL | MOD_SHIFT, VK_H,     "Ctrl+Shift+H"),
            (HK_VIS_4,   MOD_CONTROL,             VK_H,     "Ctrl+H"),
            (HK_OP_DEC,  MOD_ALT,                 VK_D,     "Alt+D"),
            (HK_OP_INC,  MOD_ALT,                 VK_I,     "Alt+I"),
            (HK_OP_DEC2, MOD_ALT | MOD_SHIFT,     VK_D,     "Alt+Shift+D"),
            (HK_OP_INC2, MOD_ALT | MOD_SHIFT,     VK_I,     "Alt+Shift+I"),
            (HK_OP_DEC3, MOD_CONTROL,             VK_OEM_4, "Ctrl+["),
            (HK_OP_INC3, MOD_CONTROL,             VK_OEM_6, "Ctrl+]"),
        ]

        ERROR_HOTKEY_ALREADY_REGISTERED = 1409
        registered_ids = []

        def _register(cands):
            """Register each candidate; return the ones refused as already taken."""
            taken = []
            for cand in cands:
                hk_id, mods, vk, name = cand
                # Try with MOD_NOREPEAT first, then fallback without it
                if user32.RegisterHotKey(None, hk_id, mods | MOD_NOREPEAT, vk) or \
                   user32.RegisterHotKey(None, hk_id, mods, vk):
                    registered_ids.append(hk_id)
                    continue
                err = ctypes.get_last_error()
                if err == ERROR_HOTKEY_ALREADY_REGISTERED:
                    taken.append(cand)
                else:
                    print(f"[Hotkey] {name} registration skipped (error {err})")
            return taken

        # Error 1409 almost always means an earlier overlay (often hidden via
        # Ctrl+H, so invisible and off the taskbar) still owns the keys — then
        # Alt+D/Alt+I etc. silently drive THAT window, not this one. Newest
        # launch wins: close the old instance and take the keys over.
        taken = _register(candidates)
        if taken and self._close_other_instances():
            for _ in range(20):                  # wait up to ~2 s for it to exit
                time.sleep(0.1)
                taken = _register(taken)
                if not taken:
                    break
            if not taken:
                print("[Hotkey] Closed a previous overlay instance and took over its hotkeys.")
        for _, _, _, name in taken:
            print(f"[Hotkey] {name} registration skipped (already in use by another program)")

        # Fallback: opacity keys RegisterHotKey couldn't take go through the
        # `keyboard` low-level hook instead (no double-fire: only for failed ids).
        fallback = [(hk, d) for hk_id, hk, d in ((HK_OP_DEC,  "alt+d",  -10),
                                                 (HK_OP_INC,  "alt+i",   10),
                                                 (HK_OP_DEC3, "ctrl+[", -10),
                                                 (HK_OP_INC3, "ctrl+]",  10))
                    if hk_id not in registered_ids]
        if fallback:
            try:
                import keyboard
                for hk, d in fallback:
                    keyboard.add_hotkey(
                        hk, lambda d=d: self.root.after(0, lambda: self._adjust_opacity(d)),
                        suppress=False)
                print(f"[Hotkey] keyboard-hook fallback for: {', '.join(h for h, _ in fallback)}")
            except Exception as e:           # noqa: BLE001 — optional dependency
                print(f"[Hotkey] keyboard-hook fallback unavailable: {e}")

        if not registered_ids:
            print("[Hotkey] Warning: All candidate global hotkeys failed to register.")
            return

        self._hotkey_ids = registered_ids

        msg = wintypes.MSG()
        while True:
            r = user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if r in (0, -1):                 # WM_QUIT or error
                break
            if msg.message == WM_HOTKEY and msg.wParam in registered_ids:
                try:
                    if msg.wParam in (HK_VIS_1, HK_VIS_2, HK_VIS_3, HK_VIS_4):
                        self.root.after(0, self._toggle_visibility)
                    elif msg.wParam in (HK_OP_DEC, HK_OP_DEC2, HK_OP_DEC3):
                        self.root.after(0, lambda: self._adjust_opacity(-10))
                    elif msg.wParam in (HK_OP_INC, HK_OP_INC2, HK_OP_INC3):
                        self.root.after(0, lambda: self._adjust_opacity(10))
                except Exception:            # noqa: BLE001 — root gone, stop the loop
                    break

        for hk_id in registered_ids:
            try:
                user32.UnregisterHotKey(None, hk_id)
            except Exception:                    # noqa: BLE001
                pass

    def _close_other_instances(self):
        """Ask every other overlay process's main window to close (WM_CLOSE runs
        its normal _quit teardown). Matches Tk's toplevel class + our window
        title, skipping this process. Returns how many were asked."""
        from ctypes import wintypes
        user32 = self._user32
        user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND,
                                         wintypes.LPCWSTR, wintypes.LPCWSTR]
        user32.FindWindowExW.restype  = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND,
                                                    ctypes.POINTER(wintypes.DWORD)]
        user32.PostMessageW.argtypes = [wintypes.HWND, wintypes.UINT,
                                        wintypes.WPARAM, wintypes.LPARAM]
        WM_CLOSE = 0x0010
        me, asked, hwnd = os.getpid(), 0, None
        while True:
            hwnd = user32.FindWindowExW(None, hwnd, "TkTopLevel", "AsusServiceOLED")
            if not hwnd:
                break
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value and pid.value != me:
                user32.PostMessageW(hwnd, WM_CLOSE, 0, 0)
                asked += 1
                print(f"[Hotkey] asked previous overlay instance (PID {pid.value}) to close")
        return asked

    def _toggle_visibility(self):
        """Hide the overlay, or bring it back on top and focus it."""
        try:
            is_viewable = False
            try:
                is_viewable = bool(self.root.winfo_viewable())
            except Exception:
                pass

            if self._hidden or not is_viewable:
                self.root.deiconify()
                self.root.overrideredirect(True)      # stay borderless after re-show
                self.root.attributes("-topmost", True)
                self._cloak(self.root)                # re-assert capture cloaking
                self.root.lift()
                self.root.focus_force()
                try:
                    inner = self.root.winfo_id()
                    hwnd = self._user32.GetParent(inner) or inner
                    HWND_TOPMOST = -1
                    SWP_NOMOVE = 0x0002
                    SWP_NOSIZE = 0x0001
                    SWP_SHOWWINDOW = 0x0040
                    self._user32.SetWindowPos(
                        hwnd, HWND_TOPMOST, 0, 0, 0, 0,
                        SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
                    )
                    self._user32.SetForegroundWindow(hwnd)
                except Exception:
                    pass
                self._hidden = False
            else:
                self.root.withdraw()
                self._hidden = True
        except (tk.TclError, Exception):
            pass


# ── .ENV LOADER ──────────────────────────────────────────────────────────────

def _load_dotenv():
    """Load KEY=VALUE pairs from a .env file next to overlay.py (no external deps)."""
    env_path = os.path.join(_app_dir(), ".env")
    if not os.path.exists(env_path):
        return
    # utf-8-sig strips a BOM — Windows Notepad writes UTF-8 with BOM by default,
    # which would otherwise glue ﻿ onto the first key and break the lookup.
    with open(env_path, encoding="utf-8-sig") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            k = k.strip(); v = v.strip().strip('"').strip("'")
            if k and k not in os.environ:   # CLI env always wins
                os.environ[k] = v


def _print_local_ip(port):
    import socket
    try:    ip = socket.gethostbyname(socket.gethostname())
    except: ip = "127.0.0.1"
    print(f"Local WebSocket server started.\nOpen the web UI and enter: {ip}:{port}")


# ── ENTRY POINT ──────────────────────────────────────────────────────────────

def main():
    _load_dotenv()
    root = tk.Tk()
    app  = OverlayApp(root)
    # Ensure copilot/STT child processes + global hotkey are torn down on any
    # window-manager close, not just the in-app ✕ / Escape paths.
    root.protocol("WM_DELETE_WINDOW", app._quit)

    args = sys.argv[1:]

    if "--firebase" in args:
        idx = args.index("--firebase")
        # URL arg is optional — falls back to FIREBASE_URL from .env
        if idx + 1 < len(args) and not args[idx + 1].startswith("--"):
            url = args[idx + 1]
        else:
            url = os.environ.get("FIREBASE_URL", "")
        if url:
            app.start_firebase_sync(url)
        else:
            print("No Firebase URL provided. Pass it as: --firebase <URL>  "
                  "or set FIREBASE_URL=<URL> in a .env file next to overlay.py")
    elif "--local" in args:
        port = int(args[args.index("--port") + 1]) if "--port" in args else 8765
        app.start_local_ws_server(port)
        _print_local_ip(port)

    if args and not args[0].startswith("--"):
        app.load_file(args[0])

    if not app._sync_mode:
        # No CLI mode flag — auto-start from .env if values are present
        if os.environ.get("FIREBASE_URL"):
            print(f"Auto-connecting to Firebase from .env …")
            app.start_firebase_sync(os.environ["FIREBASE_URL"])
        elif os.environ.get("LOCAL_WS", "").lower() in ("1", "true", "yes"):
            port = int(os.environ.get("LOCAL_WS_PORT", "8765"))
            app.start_local_ws_server(port)
            _print_local_ip(port)

    root.mainloop()
    # mainloop returned -> the window is gone. _quit() already did best-effort
    # teardown (engine.stop terminates the STT child, keyboard.unhook_all removes
    # the global hook). But a surviving non-daemon RealtimeSTT child can still
    # wedge multiprocessing's atexit join — leaving the PROCESS (and its audio
    # capture) alive after the window closes, which is a privacy leak. Kill any
    # child that's left, drop the keyboard hook, then force-exit so the process
    # ALWAYS dies. Terminate BEFORE os._exit so the capture child isn't orphaned.
    try:
        import multiprocessing
        for p in multiprocessing.active_children():
            try:
                p.terminate()
            except Exception:            # noqa: BLE001
                pass
        for p in multiprocessing.active_children():
            p.join(timeout=1.0)
    except Exception:                    # noqa: BLE001
        pass
    try:
        import keyboard
        keyboard.unhook_all()
    except Exception:                    # noqa: BLE001
        pass
    os._exit(0)                          # guarantee the red ✕ ends the script


if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()   # safe under RealtimeSTT's spawn child procs
    main()
