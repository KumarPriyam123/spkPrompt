import asyncio
import os
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch
from uuid import uuid4

import aioice
from aiortc import RTCPeerConnection
from aiortc.mediastreams import MediaStreamError

from screen_receiver import ScreenReceiver, active_share, turn_server


def offer(**fields):
    return {"id": str(uuid4()), "offer": "sdp", "expires": time.time() * 1000 + 60000, **fields}


UDP = "turn:relay.example:3478?transport=udp"
TLS = "turns:relay.example:443?transport=tcp"
RELAY = {"urls": [UDP, TLS], "username": "user", "credential": "password"}


@patch.dict(os.environ, TURN_URL="")
class ShareTests(unittest.TestCase):
    def test_active_share_with_and_without_session(self):
        legacy = offer()
        current = offer(session=str(uuid4()), attempt=1, ice=[RELAY])
        for share in (legacy, current):
            self.assertEqual(active_share(share), share)
            receiver = ScreenReceiver("https://example.invalid", share)
            self.assertEqual(receiver.session, share.get("session", share["id"]))
        for value in (None, {}, offer(error="lost"), offer(expires=1), offer(offer=""),
                      offer(id="bad"), offer(session=[]), offer(expires="bad")):
            with self.subTest(value=value):
                self.assertIsNone(active_share(value))

    def test_relay_rotates_across_urls_and_servers(self):
        other = {"urls": ["turn:other.example"], "username": "other", "credential": "secret"}
        for attempt, url, entry in ((0, UDP, RELAY), (1, TLS, RELAY),
                                    (2, "turn:other.example", other), (3, UDP, RELAY)):
            with self.subTest(attempt=attempt):
                server = turn_server(offer(ice=[RELAY, other], attempt=attempt))
                self.assertEqual((server.urls, server.username, server.credential),
                                 (url, entry["username"], entry["credential"]))

    def test_bad_ice_does_not_reject_the_offer(self):
        for ice in (None, RELAY, [], [RELAY] * 9, [None, "turn:bad", {}],
                    [dict(RELAY, urls=UDP)], [dict(RELAY, username=1)],
                    [dict(RELAY, credential=None)], [dict(RELAY, urls=[1, "stun:x", "turn:"])]):
            with self.subTest(ice=ice):
                share = offer(ice=ice)
                self.assertEqual(active_share(share), share)
                self.assertIsNone(turn_server(share))
        mixed = [False, dict(RELAY, urls=["https://bad", None, TLS])]
        self.assertEqual(turn_server(offer(ice=mixed)).urls, TLS)

    def test_environment_overrides_share(self):
        with patch.dict(os.environ, TURN_URL="turn:local", TURN_USERNAME="local", TURN_PASSWORD="key"):
            server = turn_server(offer(ice=[RELAY], attempt=1))
            self.assertEqual((server.urls, server.username, server.credential),
                             ("turn:local", "local", "key"))


class ReceiverTests(unittest.TestCase):
    def setUp(self):
        self.share = offer(session=str(uuid4()), attempt=0)
        self.receiver = ScreenReceiver("https://example.invalid", self.share)
        self.http = Mock()
        self.http.get.return_value.headers = {"ETag": "etag"}
        self.http.get.return_value.json.side_effect = lambda: self.share.copy()
        self.http.put.side_effect = self.write
        session = patch("screen_receiver.requests.Session")
        session.start().return_value.__enter__.return_value = self.http
        self.addCleanup(session.stop)

    def write(self, url, json, headers, timeout):
        self.share = json
        return Mock(status_code=200)

    def run_peer(self, state, recv):
        track = SimpleNamespace(kind="video", recv=AsyncMock(side_effect=recv))
        peer = Mock(connectionState=state, setRemoteDescription=AsyncMock(), createAnswer=AsyncMock(),
                    setLocalDescription=AsyncMock(), close=AsyncMock())
        peer.getReceivers.return_value = [SimpleNamespace(track=track)]
        peer.localDescription.sdp = "answer"
        with patch("screen_receiver.RTCPeerConnection", return_value=peer):
            self.receiver.run()
        peer.close.assert_awaited_once()
        self.assertTrue(self.receiver.done)
        return track.recv

    def assert_loss(self):
        self.assertEqual(self.share["answer"], "answer")
        self.assertEqual(self.share["receiver"], self.receiver.receiver_id)
        self.assertIn("connection lost", self.share["error"].lower())
        self.assertNotIn("dismissed", self.share)
        self.assertEqual(self.http.put.call_args.kwargs["headers"], {"If-Match": "etag"})

    def test_track_ends(self):
        self.run_peer("connected", MediaStreamError)
        self.assert_loss()

    def test_failed_peer(self):
        self.run_peer("failed", []).assert_not_awaited()
        self.assert_loss()

    def test_closed_peer(self):
        self.run_peer("closed", []).assert_not_awaited()
        self.assert_loss()

    async def run_consent(self, rtt=None):
        connection = aioice.Connection(ice_controlling=False)
        connection.remote_password = "password"
        protocol = aioice.ice.StunProtocol(connection)
        protocol.local_candidate = SimpleNamespace(component=1)
        remote = aioice.Candidate.from_sdp("1 1 udp 1 192.0.2.1 5000 typ host")
        pair = aioice.ice.CandidatePair(protocol, remote)
        connection._nominated[1] = pair
        loop = asyncio.get_running_loop()
        elapsed = 0
        probes = {}

        def send_probe(request, addr):
            sends = probes.setdefault(request.transaction_id, [])
            sends.append(elapsed)
            if rtt is not None and len(sends) == 1:
                reply = aioice.stun.Message(request.message_method, aioice.stun.Class.RESPONSE,
                                            transaction_id=request.transaction_id)
                reply.add_message_integrity(connection.remote_password.encode())
                loop.call_later(rtt, protocol.datagram_received, bytes(reply), addr)

        protocol.send_stun = send_probe
        with patch.object(loop, "time", lambda: elapsed):
            task = asyncio.create_task(connection.query_consent())
            while not task.done() and elapsed < 60:
                await asyncio.sleep(0)
                # Run ready callbacks before jumping to the next reply or timeout.
                if not loop._ready and loop._scheduled:
                    elapsed = min(60, loop._scheduled[0].when())
            if task.done():
                await task
            else:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
        return connection, elapsed, list(probes.values()), pair.stats

    def test_silent_network_loss_expires_consent(self):
        for jitter, expected in ((0, 9.3), (1, 11.7)):
            with self.subTest(jitter=jitter), patch("aioice.ice.random.random", return_value=jitter):
                connection, elapsed, probes, _ = asyncio.run(self.run_consent())
                self.assertTrue(connection._closed)
                self.assertEqual(len(probes), 3)
                for first, retry in probes:
                    self.assertAlmostEqual(retry - first, 0.5)
                self.assertAlmostEqual(elapsed - probes[-1][0], 1.5)
                self.assertAlmostEqual(elapsed, expected)
                # A cut can start just as the first probe goes out.
                self.assertGreaterEqual(probes[-1][0] - probes[0][0], 5)
                self.assertLessEqual(elapsed, 12)

    @patch("aioice.ice.random.random", return_value=0)
    def test_slow_consent_replies_keep_connection_open(self, jitter):
        connection, elapsed, probes, stats = asyncio.run(self.run_consent(rtt=1.2))
        self.assertEqual(elapsed, 60)
        self.assertFalse(connection._closed)
        self.assertGreater(len(probes), 0)
        self.assertEqual(stats.responses_received, len(probes))

    def test_silent_relay_does_not_delay_connection_closed(self):
        class Relay(asyncio.DatagramProtocol):
            release_requested = False

            def connection_made(self, transport):
                self.transport = transport

            def datagram_received(self, data, addr):
                request = aioice.stun.parse_message(data)
                if request.message_method == aioice.stun.Method.ALLOCATE:
                    reply = aioice.stun.Message(request.message_method, aioice.stun.Class.RESPONSE,
                                                transaction_id=request.transaction_id)
                    reply.attributes["LIFETIME"] = 600
                    reply.attributes["XOR-MAPPED-ADDRESS"] = addr
                    reply.attributes["XOR-RELAYED-ADDRESS"] = self.transport.get_extra_info("sockname")
                    self.transport.sendto(bytes(reply), addr)
                elif (request.message_method == aioice.stun.Method.REFRESH
                      and request.attributes.get("LIFETIME") == 0):
                    self.release_requested = True

        async def close_relay():
            loop = asyncio.get_running_loop()
            server, relay = await loop.create_datagram_endpoint(Relay, local_addr=("127.0.0.1", 0))
            try:
                connection = aioice.Connection(ice_controlling=False, turn_server=server.get_extra_info("sockname"),
                                               transport_policy=aioice.TransportPolicy.RELAY)
                await connection.gather_candidates()
                self.assertEqual([c.type for c in connection.local_candidates], ["relay"])
                transport = connection._protocols[0].transport
                client = transport._TurnTransport__inner_protocol
                sock = client.transport.get_extra_info("socket")
                refresh = client.refresh_task
                event, _ = await asyncio.wait_for(
                    asyncio.gather(connection.get_event(), connection.close()), 2)
                self.assertIsInstance(event, aioice.ConnectionClosed)
                self.assertTrue(relay.release_requested)
                self.assertTrue(client.transport.is_closing())
                self.assertEqual(sock.fileno(), -1)
                self.assertFalse(client.transactions)
                self.assertTrue(refresh.done())
                transport._TurnTransport__close_task.result()
            finally:
                server.close()

        asyncio.run(close_relay())

    def test_no_first_frame(self):
        with patch("screen_receiver.time", wraps=time) as clock:
            clock.monotonic.side_effect = [0, 0, 20, 20]
            self.run_peer("connected", [TimeoutError]).assert_awaited_once()
        self.assert_loss()

    def test_connected_static_picture_survives_expiry_and_silence(self):
        self.receiver.expires = 1
        frame = SimpleNamespace(width=640, height=480)
        with patch("screen_receiver.time", wraps=time) as clock:
            clock.monotonic.side_effect = [0, 0, 1, 90]
            recv = self.run_peer("connected", [frame, TimeoutError, MediaStreamError])
        self.assertEqual(recv.await_count, 3)
        self.assert_loss()

    def test_lease_ends_unconnected_attempt(self):
        self.receiver.expires = 1
        self.run_peer("connecting", []).assert_not_awaited()
        self.assertNotIn("error", self.share)

    @patch.dict(os.environ, TURN_URL="")
    @patch("aioice.ice.get_host_addresses", return_value=[])
    @patch("aioice.ice.relayed_candidate", side_effect=OSError("unreachable"))
    def test_unreachable_relay_still_sends_answer(self, relay, addresses):
        async def video_offer():
            peer = RTCPeerConnection()
            try:
                peer.addTransceiver("video", direction="sendonly")
                return (await peer.createOffer()).sdp
            finally:
                await peer.close()

        self.share.update(offer=asyncio.run(video_offer()), ice=[RELAY], attempt=1)
        self.receiver = ScreenReceiver("https://example.invalid", self.share)

        def accept_answer(*args, **kwargs):
            self.receiver.stop.set()
            return self.write(*args, **kwargs)

        self.http.put.side_effect = accept_answer
        self.receiver.run()
        relay.assert_awaited_once()
        self.assertEqual(relay.call_args.kwargs["turn_server"], ("relay.example", 443))
        self.assertIn("m=video", self.share["answer"])
        self.assertNotIn("error", self.share)

    def test_stop_during_negotiation_closes_peer_without_writing(self):
        async def negotiate(description):
            self.receiver.close()
            await asyncio.sleep(0)

        peer = Mock(setRemoteDescription=AsyncMock(side_effect=negotiate), close=AsyncMock())
        with patch("screen_receiver.RTCPeerConnection", return_value=peer):
            self.receiver.run()
        peer.close.assert_awaited_once()
        self.assertTrue(self.receiver.done)
        self.assertIsNone(self.receiver.error)
        self.http.put.assert_not_called()

    def test_dismiss_after_loss(self):
        self.run_peer("failed", [])
        self.assert_loss()
        self.receiver.stop.set()
        self.receiver.dismiss()
        self.assertEqual(self.share["error"], "The presenter closed the shared screen.")
        self.assertIs(self.share["dismissed"], True)

    def test_refuse_unanswered_attempt(self):
        self.receiver.dismiss()
        self.assertEqual(self.share["error"], "The presenter closed the shared screen.")
        self.assertIs(self.share["dismissed"], True)
        self.assertNotIn("answer", self.share)

    def test_stopped_during_read_does_not_report_loss(self):
        self.share.update(receiver=self.receiver.receiver_id, answer="answer")
        self.http.get.return_value.json.side_effect = lambda: self.receiver.stop.set() or self.share
        self.assertFalse(self.receiver.update_signal(self.http, error="lost"))
        self.http.put.assert_not_called()

    def test_replaced_attempt_during_conditional_write(self):
        self.share.update(receiver=self.receiver.receiver_id, answer="answer")
        new = offer(session=self.share["session"], attempt=1)

        def replace(*args, **kwargs):
            self.share = new
            return Mock(status_code=412)

        self.http.put.side_effect = replace
        self.assertFalse(self.receiver.update_signal(self.http, error="lost"))
        self.receiver.stop.set()
        self.receiver.dismiss()
        self.http.put.assert_called_once()
        self.assertNotIn("error", new)

    def test_other_receiver_answer_is_untouched(self):
        self.share.update(receiver=str(uuid4()), answer="other")
        self.assertFalse(self.receiver.update_signal(self.http, answer="answer"))
        self.assertFalse(self.receiver.update_signal(self.http, error="lost"))
        self.http.put.assert_not_called()
