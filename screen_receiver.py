"""Receive one screen share announced in the overlay's Firebase room."""
import asyncio
import os
import re
import threading
import time
from uuid import uuid4

import aioice
import requests
from aiortc import RTCConfiguration, RTCIceServer, RTCPeerConnection, RTCSessionDescription
from aiortc.mediastreams import MediaStreamError

SHARE_NODE = "screen_share"
# aioice waits up to 5 s for every network adapter's STUN reply before the
# answer can be sent. A reachable STUN server replies in well under a second;
# adapters that cannot reach it (VPN, Hyper-V, WSL) would only add delay.
STUN_TIMEOUT = 2.0

_component_candidates = aioice.Connection.get_component_candidates


async def _gather_quickly(self, component, addresses, timeout=5):
    if not self.turn_server:  # TURN allocations keep the full timeout
        timeout = min(timeout, STUN_TIMEOUT)
    return await _component_candidates(self, component, addresses, timeout)


aioice.Connection.get_component_candidates = _gather_quickly


def active_share(value):
    if not isinstance(value, dict) or value.get("error"):
        return None
    share_id, offer, expires = (value.get(key) for key in ("id", "offer", "expires"))
    if (isinstance(share_id, str) and re.fullmatch(r"[0-9a-f-]{36}", share_id)
            and isinstance(offer, str) and 0 < len(offer) <= 48000
            and type(expires) in (int, float) and expires > time.time() * 1000):
        return value
    return None


def fit_image(frame, box):
    """Convert a decoded frame to RGB at the size it is shown, in one pass."""
    width, height = box
    scale = min(width / frame.width, height / frame.height)
    size = (max(1, round(frame.width * scale)), max(1, round(frame.height * scale)))
    if size == (frame.width, frame.height):
        return frame.to_image()
    # Scaling straight from YUV avoids a second resample of the RGB image.
    # Bicubic keeps small text sharp when shrinking; Lanczos keeps edges crisp
    # when a small snip is enlarged.
    return frame.to_image(width=size[0], height=size[1],
                          interpolation="BICUBIC" if scale < 1 else "LANCZOS")


class ScreenReceiver:
    def __init__(self, db_url, share):
        self.url = f"{db_url}/overlay/{SHARE_NODE}.json"
        self.receiver_id = str(uuid4())
        self.id = share["id"]
        self.offer = share["offer"]
        self.expires = share["expires"]
        self.stop = threading.Event()
        self.frame = None          # (monotonic time, PIL image sized to self.target, BGRX bytes or None)
        self.target = None         # (width, height) of the overlay's video area
        self.want_bgrx = False     # also produce raw BGRX bytes, for crisp_view
        self.source_size = None    # (width, height) of the incoming video
        self.fps = 0.0
        self.done = False
        self.error = None
        self.dismissed = False
        self._latest = None        # newest decoded frame, waiting to be converted
        self._sequence = 0
        self._changed = threading.Condition()

    def set_target(self, width, height):
        """Called from the UI thread when the video area is resized."""
        with self._changed:
            if self.target != (width, height):
                self.target = (width, height)
                self._changed.notify()

    def render(self):
        """Convert only the newest frame, off the network event loop.

        Frames that arrive while one is being converted are skipped, so the
        picture never falls behind the stream."""
        rendered = None
        while not self.done:
            with self._changed:
                self._changed.wait_for(
                    lambda: self.done or (self._latest is not None and self.target is not None
                                          and (self._sequence, self.target) != rendered), 0.5)
                frame, key = self._latest, (self._sequence, self.target)
            if self.done or frame is None or key[1] is None or key == rendered:
                continue
            rendered = key
            try:
                image = fit_image(frame, key[1])
                raw = image.tobytes("raw", "BGRX") if self.want_bgrx else None
                self.frame = (time.monotonic(), image, raw)
            except Exception as exc:  # noqa: BLE001 - one bad frame must not end the share
                print(f"[Screen share] Could not draw a frame: {type(exc).__name__}: {exc}")

    def run(self):
        threading.Thread(target=self.render, name="screen-render", daemon=True).start()
        with requests.Session() as session:
            try:
                asyncio.run(self.receive(session))
            except (MediaStreamError, asyncio.CancelledError):
                pass
            except TimeoutError:
                self.error = "The overlay stopped receiving video. Start the share again."
            except (OSError, ValueError, requests.RequestException) as exc:
                print(f"[Screen share] {type(exc).__name__}: {exc}")
                self.error = "The overlay could not connect to the screen share."
            except Exception as exc:
                print(f"[Screen share] {type(exc).__name__}: {exc}")
                self.error = "The overlay could not play the screen share."
            finally:
                with self._changed:
                    self.done = True
                    self._changed.notify()
                detail = "The presenter closed the shared screen." if self.dismissed else self.error
                if detail:
                    try:
                        self.update_signal(session, error=detail)
                    except requests.RequestException:
                        pass

    def update_signal(self, session, **fields):
        for _ in range(4):
            response = session.get(self.url, headers={"X-Firebase-ETag": "true"}, timeout=5)
            response.raise_for_status()
            share = active_share(response.json())
            if not share or share["id"] != self.id:
                return False
            if "answer" in fields and (self.stop.is_set() or share.get("answer")):
                return False
            if "error" in fields and share.get("receiver") != self.receiver_id:
                # A different overlay might have answered first.
                return False
            response = session.put(self.url, json={**share, **fields},
                                   headers={"If-Match": response.headers["ETag"]}, timeout=5)
            if response.status_code != 412:
                response.raise_for_status()
                return True
        return False

    async def receive(self, session):
        servers = [RTCIceServer("stun:stun.l.google.com:19302")]
        if os.getenv("TURN_URL"):
            servers.append(RTCIceServer(os.environ["TURN_URL"], os.getenv("TURN_USERNAME"),
                                        os.getenv("TURN_PASSWORD")))
        peer = RTCPeerConnection(RTCConfiguration(servers))
        try:
            await peer.setRemoteDescription(RTCSessionDescription(self.offer, "offer"))
            tracks = [receiver.track for receiver in peer.getReceivers()
                      if receiver.track and receiver.track.kind == "video"]
            if len(tracks) != 1:
                raise ValueError("Expected one incoming video track")
            await asyncio.wait_for(peer.setLocalDescription(await peer.createAnswer()), 12)
            if not await asyncio.to_thread(self.update_signal, session, answer=peer.localDescription.sdp,
                                           receiver=self.receiver_id):
                return
            track = tracks[0]
            started = window = time.monotonic()
            count = 0
            while not self.stop.is_set() and time.time() * 1000 < self.expires:
                try:
                    frame = await asyncio.wait_for(track.recv(), 0.5)
                except TimeoutError:
                    if peer.connectionState == "failed" or (
                            self._latest is None and time.monotonic() - started >= 20):
                        raise
                    frame = None
                if frame is not None:
                    count += 1
                    self.source_size = (frame.width, frame.height)
                    # Hand the frame to the render thread; converting it here
                    # would stall packet handling on this event loop.
                    with self._changed:
                        self._latest = frame
                        self._sequence += 1
                        self._changed.notify()
                now = time.monotonic()
                if now - window >= 1:
                    self.fps = count / (now - window)
                    window, count = now, 0
        finally:
            await peer.close()
