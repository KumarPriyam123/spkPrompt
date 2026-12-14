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
from aiortc.rtcicetransport import parse_stun_turn_uri

SHARE_NODE = "screen_share"
DISMISSED = "The presenter closed the shared screen."
CONNECTION_LOST = "Screen share connection lost."
# aioice waits up to 5 s for every network adapter's STUN reply before the
# answer can be sent. Limit the delay from unreachable adapters (VPN, Hyper-V,
# WSL), allowing an extra second for TURN allocation.
STUN_TIMEOUT = 2.0
TURN_TIMEOUT = 3.0

# Retry after 0.5 s to accept slow replies for 1.5 s. With a 2 s interval
# (±20%), three missed consent probes detect silent loss in 9.3–11.7 s.
aioice.ice.CONSENT_INTERVAL = 2
aioice.ice.CONSENT_FAILURES = 3

_stun_request = aioice.ice.StunProtocol.request


async def _retry_consent(self, request, addr, integrity_key=None, retransmissions=None):
    # Only consent sets zero retries. Gathering and connectivity checks use None.
    if retransmissions == 0:
        retransmissions = 1
    return await _stun_request(self, request, addr, integrity_key, retransmissions)


aioice.ice.StunProtocol.request = _retry_consent

_component_candidates = aioice.Connection.get_component_candidates


async def _gather_quickly(self, component, addresses, timeout=5):
    timeout = min(timeout, TURN_TIMEOUT if self.turn_server else STUN_TIMEOUT)
    return await _component_candidates(self, component, addresses, timeout)


aioice.Connection.get_component_candidates = _gather_quickly

_delete_allocation = aioice.turn.TurnClientMixin.delete


async def _release_quickly(self):
    # A silent relay would delay ConnectionClosed until all retries finish.
    # Let the allocation expire and skip waiting for TLS shutdown on timeout.
    try:
        await asyncio.wait_for(_delete_allocation(self), 1)
    except (TimeoutError, OSError):
        self.transport.abort()


aioice.turn.TurnClientMixin.delete = _release_quickly


def share_record(value):
    """Keep the identity of an expired or finished attempt distinct from a deletion."""
    if not isinstance(value, dict):
        return None
    share_id, offer, expires = (value.get(key) for key in ("id", "offer", "expires"))
    for key in (share_id, value.get("session", share_id)):
        if not isinstance(key, str) or not re.fullmatch(r"[0-9a-f-]{36}", key):
            return None
    if (isinstance(offer, str) and 0 < len(offer) <= 48000
            and type(expires) in (int, float)):
        return value
    return None


def active_share(value):
    share = share_record(value)
    if share and not share.get("error") and share["expires"] > time.time() * 1000:
        return share
    return None


def turn_server(share):
    """aiortc uses only one TURN URL. Try the next transport on each retry."""
    if os.getenv("TURN_URL"):
        return RTCIceServer(os.environ["TURN_URL"], os.getenv("TURN_USERNAME"),
                            os.getenv("TURN_PASSWORD"))
    ice = share.get("ice")
    if not isinstance(ice, list) or len(ice) > 8:
        return None
    servers = []
    for entry in ice:
        if not isinstance(entry, dict) or not isinstance(entry.get("urls"), list):
            continue
        username, credential = entry.get("username"), entry.get("credential")
        if not isinstance(username, str) or not isinstance(credential, str):
            continue
        for url in entry["urls"]:
            if not isinstance(url, str) or not url.startswith(("turn:", "turns:")):
                continue
            try:
                parse_stun_turn_uri(url)
            except ValueError:
                continue
            servers.append(RTCIceServer(url, username, credential))
    attempt = share.get("attempt", 0)
    if type(attempt) is not int or attempt < 0:
        attempt = 0
    return servers[attempt % len(servers)] if servers else None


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
        self.session = share.get("session", self.id)
        self.turn = turn_server(share)
        self.offer = share["offer"]
        self.expires = share["expires"]
        self.stop = threading.Event()
        self._receive_task = None
        self.frame = None          # (monotonic time, PIL image sized to self.target, BGRX bytes or None)
        self.target = None         # (width, height) of the overlay's video area
        self.want_bgrx = False     # also produce raw BGRX bytes, for crisp_view
        self.source_size = None    # (width, height) of the incoming video
        self.fps = 0.0
        self.done = False
        self.error = None
        self._latest = None        # newest decoded frame, waiting to be converted
        self._sequence = 0
        self._changed = threading.Condition()

    def set_target(self, width, height):
        """Called from the UI thread when the video area is resized."""
        with self._changed:
            if self.target != (width, height):
                self.target = (width, height)
                self._changed.notify()

    def close(self):
        """Interrupt negotiation or recv without waiting for either on the UI thread."""
        self.stop.set()
        task = self._receive_task
        if task:
            try:
                task.get_loop().call_soon_threadsafe(self._cancel_receive)
            except RuntimeError:
                pass  # asyncio.run already closed the loop

    def _cancel_receive(self):
        if self._receive_task:  # never interrupt peer.close()
            self._receive_task.cancel()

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
        renderer = threading.Thread(target=self.render, name="screen-render", daemon=True)
        renderer.start()
        with requests.Session() as session:
            try:
                if not self.stop.is_set():
                    asyncio.run(self.receive(session))
            except asyncio.CancelledError:
                pass
            except (MediaStreamError, TimeoutError):
                self.error = CONNECTION_LOST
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
                renderer.join()
                if self.error and not self.stop.is_set():
                    try:
                        self.update_signal(session, error=self.error)
                    except requests.RequestException:
                        pass

    def dismiss(self):
        """Also works before the answer or after a loss has already been reported."""
        with requests.Session() as session:
            try:
                self.update_signal(session, error=DISMISSED, dismissed=True)
            except requests.RequestException:
                pass

    def update_signal(self, session, **fields):
        dismissing = fields.get("dismissed")
        for _ in range(4):
            if self.stop.is_set() and not dismissing:
                return False
            response = session.get(self.url, headers={"X-Firebase-ETag": "true"}, timeout=5)
            response.raise_for_status()
            share = share_record(response.json())
            if not share or share["id"] != self.id or share.get("session", self.id) != self.session:
                return False
            if share.get("dismissed") or (not dismissing and (self.stop.is_set() or share.get("error"))):
                return False
            if "answer" in fields:
                if share.get("answer") or not active_share(share):
                    return False
            elif share.get("receiver") != self.receiver_id and (share.get("answer") or not dismissing):
                # Another overlay may have answered first. Only dismissal can
                # end an unclaimed offer, including a retry we won't display.
                return False
            response = session.put(self.url, json={**share, **fields},
                                   headers={"If-Match": response.headers["ETag"]}, timeout=5)
            if response.status_code != 412:
                response.raise_for_status()
                return True
        return False

    async def receive(self, session):
        servers = [RTCIceServer("stun:stun.l.google.com:19302")]
        if self.turn:
            servers.append(self.turn)
        peer = RTCPeerConnection(RTCConfiguration(servers))
        self._receive_task = asyncio.current_task()
        try:
            if self.stop.is_set():
                return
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
            while not self.stop.is_set():
                if peer.connectionState in ("failed", "closed"):
                    raise MediaStreamError
                if self._latest is None and time.monotonic() - started >= 20:
                    raise TimeoutError
                if peer.connectionState != "connected" and time.time() * 1000 >= self.expires:
                    break
                try:
                    frame = await asyncio.wait_for(track.recv(), 0.5)
                except TimeoutError:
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
            self._receive_task = None
            # Peer shutdown also waits for media tasks and other transports.
            try:
                await asyncio.wait_for(peer.close(), 2)
            except TimeoutError:
                pass
