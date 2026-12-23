from __future__ import annotations

import asyncio
import sys
import types
import unittest
from typing import Any

from meshgram.config import MeshgramSettings
from meshgram.types import SendMeshAction


def _install_meshcore_stub() -> tuple[types.ModuleType, type, type, list]:
    """Inject a minimal stub for the ``meshcore`` package into ``sys.modules``."""

    sent: list[dict[str, Any]] = []

    class _EventType:
        ERROR = "ERROR"
        MSG_SENT = "MSG_SENT"
        MSG_OK = "MSG_OK"
        ACK = "ACK"
        CONTACT_MSG_RECV = "CONTACT_MSG_RECV"
        CHANNEL_MSG_RECV = "CHANNEL_MSG_RECV"
        NEW_CONTACT = "NEW_CONTACT"
        CONTACTS = "CONTACTS"
        CHANNEL_INFO = "CHANNEL_INFO"
        RX_LOG_DATA = "RX_LOG_DATA"
        SIGNATURE = "SIGNATURE"

    class _Event:
        def __init__(self, type_: str, payload: Any):
            self.type = type_
            self.payload = payload

    class _Commands:
        def __init__(self, sink: list[dict[str, Any]]):
            self._sink = sink
            self.channel_requests: list[int] = []

        async def send_msg(self, dst: Any, msg: str, timestamp: Any = None) -> _Event:
            self._sink.append({"kind": "dm", "dst": dst, "msg": msg})
            return _Event(_EventType.MSG_SENT, {"expected_ack": b"\xde\xad\xbe\xef"})

        async def send_chan_msg(self, chan: int, msg: str, timestamp: Any = None) -> _Event:
            self._sink.append({"kind": "channel", "channel": chan, "msg": msg})
            return _Event(_EventType.MSG_OK, {})

        async def get_contacts(self, lastmod: int = 0) -> _Event:
            return _Event(_EventType.CONTACTS, {"deadbeefdeadbeef": {"adv_name": "Alice", "public_key": "deadbeefdeadbeef"}})

        async def sign(self, data: bytes) -> _Event:
            self.signed = data
            return _Event(_EventType.SIGNATURE, {"signature": b"\x01" * 64})

        async def get_channel(self, channel_idx: int) -> _Event:
            self.channel_requests.append(channel_idx)
            # Channel 0 is configured; the others are empty slots (zero secret).
            secret = bytes(range(16)) if channel_idx == 0 else bytes(16)
            return _Event(
                _EventType.CHANNEL_INFO,
                {"channel_idx": channel_idx, "channel_name": f"ch{channel_idx}", "channel_secret": secret},
            )

    class _MeshCore:
        def __init__(self):
            self.commands = _Commands(sent)
            self.self_info = {"public_key": "deadbeefdeadbeef0000"}
            self.is_connected = True
            self._auto_fetching = False
            self.decrypt_channel_logs_enabled = False
            self.subscribed: list[tuple[str, Any]] = []

        @classmethod
        async def create_serial(cls, device, baudrate=115200, debug=False):
            return cls()

        @classmethod
        async def create_tcp(cls, host, port, auto_reconnect=True, max_reconnect_attempts=3):
            return cls()

        @classmethod
        async def create_ble(cls, address, pin=None):
            return cls()

        def subscribe(self, event_type, callback, attribute_filters=None):
            sub = (event_type, callback)
            self.subscribed.append(sub)
            return sub

        def unsubscribe(self, sub):
            self.subscribed.remove(sub)

        async def start_auto_message_fetching(self):
            self._auto_fetching = True

        async def stop_auto_message_fetching(self):
            self._auto_fetching = False

        async def disconnect(self):
            self.is_connected = False

        def set_decrypt_channel_logs(self, value):
            self.decrypt_channel_logs_enabled = bool(value)

        async def wait_for_event(self, event_type, attribute_filters=None, timeout=None):
            return _Event(_EventType.ACK, {"code": (attribute_filters or {}).get("code", "")})

    stub = types.ModuleType("meshcore")
    stub.EventType = _EventType
    stub.MeshCore = _MeshCore
    sys.modules["meshcore"] = stub
    # Drop any cached transport so the next import uses the stub.
    sys.modules.pop("meshgram.transport.meshcore", None)
    return stub, _MeshCore, _EventType, sent


class MeshCoreTransportTests(unittest.TestCase):
    def setUp(self):
        self._stub, self._mesh_cls, self._event_cls, self._sent = _install_meshcore_stub()
        self.settings = MeshgramSettings(
            telegram_bot_token="token",
            telegram_group_id=-100,
            config_path="config.yaml",
            plugins=[],
        )
        self.settings.meshcore.bridge_channel = 0
        self.settings.meshcore.connection.mode = "serial"

    def tearDown(self):
        sys.modules.pop("meshcore", None)
        sys.modules.pop("meshgram.transport.meshcore", None)

    def _make_transport(self):
        from meshgram.transport.meshcore import MeshCoreTransport

        return MeshCoreTransport(self.settings)

    def test_send_text_without_destination_uses_channel_send(self):
        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, _noop_callback))
            action = SendMeshAction(text="hello mesh", channel_index=0)
            loop.run_until_complete(transport.asend_text(action))
        finally:
            loop.close()

        self.assertEqual(len(self._sent), 1)
        self.assertEqual(self._sent[0]["kind"], "channel")
        self.assertEqual(self._sent[0]["channel"], 0)
        self.assertEqual(self._sent[0]["msg"], "hello mesh")

    def test_send_text_with_destination_uses_dm_send(self):
        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, _noop_callback))
            action = SendMeshAction(
                text="hi",
                destination_id="deadbeefdeadbeef",
                channel_index=-1,
            )
            result = loop.run_until_complete(transport.asend_text(action))
        finally:
            loop.close()

        self.assertEqual(len(self._sent), 1)
        self.assertEqual(self._sent[0]["kind"], "dm")
        self.assertEqual(self._sent[0]["dst"], "deadbeefdeadbeef")
        self.assertEqual(result, "deadbeef")

    def test_inbound_channel_message_dispatches_event(self):
        received: list = []

        async def collector(event):
            received.append(event)

        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, collector))
            channel_callback = next(
                cb for (etype, cb) in transport._mc.subscribed if etype == self._event_cls.CHANNEL_MSG_RECV
            )
            event = self._stub_event(self._event_cls.CHANNEL_MSG_RECV, {"text": "hi", "channel_idx": 1})
            loop.run_until_complete(channel_callback(event))
        finally:
            loop.close()

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].text, "hi")
        self.assertEqual(received[0].channel_index, 1)

    def test_inbound_channel_message_with_local_pubkey_is_suppressed(self):
        received: list = []

        async def collector(event):
            received.append(event)

        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, collector))
            channel_callback = next(
                cb for (etype, cb) in transport._mc.subscribed if etype == self._event_cls.CHANNEL_MSG_RECV
            )
            event = self._stub_event(
                self._event_cls.CHANNEL_MSG_RECV,
                {
                    "text": "me: hi",
                    "channel_idx": 1,
                    "pubkey_prefix": "deadbeefdeadbe",
                },
            )
            loop.run_until_complete(channel_callback(event))
        finally:
            loop.close()

        self.assertEqual(received, [])

    def test_inbound_channel_message_same_text_from_non_local_sender_is_not_suppressed_by_default(self):
        received: list = []

        async def collector(event):
            received.append(event)

        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, collector))
            loop.run_until_complete(transport.asend_text(SendMeshAction(text="status", channel_index=1)))
            channel_callback = next(
                cb for (etype, cb) in transport._mc.subscribed if etype == self._event_cls.CHANNEL_MSG_RECV
            )
            event = self._stub_event(
                self._event_cls.CHANNEL_MSG_RECV,
                {
                    "text": "relay: status",
                    "channel_idx": 1,
                    "pubkey_prefix": "cafebabecafe",
                },
            )
            loop.run_until_complete(channel_callback(event))
        finally:
            loop.close()

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].text, "status")
        self.assertEqual(received[0].from_id, "cafebabecafe")

    def test_outbound_text_fallback_can_be_enabled_for_identity_less_echoes(self):
        received: list = []

        async def collector(event):
            received.append(event)

        self.settings.meshcore.outbound_echo_text_fallback_enabled = True
        self.settings.meshcore.outbound_echo_text_fallback_ttl_seconds = 10.0
        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, collector))
            loop.run_until_complete(transport.asend_text(SendMeshAction(text="status", channel_index=1)))
            channel_callback = next(
                cb for (etype, cb) in transport._mc.subscribed if etype == self._event_cls.CHANNEL_MSG_RECV
            )
            event = self._stub_event(
                self._event_cls.CHANNEL_MSG_RECV,
                {
                    "text": "status",
                    "channel_idx": 1,
                },
            )
            loop.run_until_complete(channel_callback(event))
        finally:
            loop.close()

        self.assertEqual(received, [])

    def test_connect_enables_channel_log_path_enrichment_when_supported(self):
        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, _noop_callback))
            self.assertTrue(transport._mc.decrypt_channel_logs_enabled)
        finally:
            loop.close()

    def test_connect_fetches_channel_info_for_log_path_enrichment(self):
        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, _noop_callback))
            self.assertEqual(transport._mc.commands.channel_requests, list(range(8)))
        finally:
            loop.close()

    def test_inbound_channel_message_preserves_path_metadata(self):
        received: list = []

        async def collector(event):
            received.append(event)

        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, collector))
            channel_callback = next(
                cb for (etype, cb) in transport._mc.subscribed if etype == self._event_cls.CHANNEL_MSG_RECV
            )
            event = self._stub_event(
                self._event_cls.CHANNEL_MSG_RECV,
                {
                    "text": "alice: Trace",
                    "channel_idx": 1,
                    "pubkey_prefix": "cafebabecafe",
                    "path_len": 3,
                    "path_hash_mode": 0,
                    "path": "ff2e02",
                },
            )
            loop.run_until_complete(channel_callback(event))
        finally:
            loop.close()

        self.assertEqual(len(received), 1)
        self.assertEqual(received[0].text, "Trace")
        self.assertEqual(received[0].raw_packet["path"], "ff2e02")
        self.assertEqual(received[0].raw_packet["path_len"], 3)
        self.assertEqual(received[0].raw_packet["path_hash_mode"], 0)

    def test_rx_log_events_reach_registered_listeners_across_reconnects(self):
        received: list = []

        async def listener(payload):
            received.append(payload)

        async def failing_listener(payload):
            raise RuntimeError("boom")

        transport = self._make_transport()
        transport.add_rx_log_listener(failing_listener)
        transport.add_rx_log_listener(listener)
        transport.add_rx_log_listener(listener)
        loop = asyncio.new_event_loop()
        try:
            for _ in range(2):
                loop.run_until_complete(transport.connect(loop, _noop_callback))
                rx_callback = next(
                    cb for (etype, cb) in transport._mc.subscribed if etype == self._event_cls.RX_LOG_DATA
                )
                event = self._stub_event(self._event_cls.RX_LOG_DATA, {"payload": "1500aabb", "snr": 5.0})
                with self.assertLogs("meshgram.transport.meshcore", level="ERROR"):
                    loop.run_until_complete(rx_callback(event))
                transport.invalidate_connection()
                loop.run_until_complete(asyncio.sleep(0))  # let teardown tasks finish
        finally:
            loop.close()

        self.assertEqual(received, [{"payload": "1500aabb", "snr": 5.0}] * 2)

    def test_channel_secrets_are_kept_for_decryption(self):
        import hashlib

        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, _noop_callback))
        finally:
            loop.close()
        secret = bytes(range(16))
        self.assertEqual(transport.channels, [{"name": "ch0", "secret": secret, "hash": hashlib.sha256(secret).hexdigest()[:2]}])

    def test_remote_rx_logs_reach_registered_listeners(self):
        received: list = []

        async def listener(payload):
            received.append(payload)
            payload["mutated"] = True

        async def failing_listener(payload):
            raise RuntimeError("boom")

        transport = self._make_transport()
        transport.add_remote_rx_log_listener(failing_listener)
        transport.add_remote_rx_log_listener(listener)
        transport.add_remote_rx_log_listener(listener)
        observation = {"payload": "1500aabb", "observer_id": "AB" * 32}
        with self.assertLogs("meshgram.transport.meshcore", level="ERROR"):
            asyncio.run(transport.dispatch_remote_rx_log(observation))
        self.assertEqual(len(received), 1)
        self.assertNotIn("mutated", observation)  # each listener gets its own copy
        transport.remove_remote_rx_log_listener(listener)
        transport.remove_remote_rx_log_listener(failing_listener)
        asyncio.run(transport.dispatch_remote_rx_log(observation))
        self.assertEqual(len(received), 1)

    def test_observers_channel_messages_reach_plugins_like_the_radios(self):
        received: list = []

        async def collector(event):
            received.append(event)

        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, collector))
            transport.local_short_name = "Base"
            packet = _channel_packet("Alice: hello there", 1234, bytes(range(16)), path=["B1", "C2"])
            observation = {"payload": packet, "observer_id": "AB" * 32, "observer_name": "Hill", "network": "LetsMesh", "snr": 4.0}
            loop.run_until_complete(transport.dispatch_remote_rx_log(observation))
            # Our own messages, heard by observers, aren't handed on; nor are channels the radio hasn't.
            loop.run_until_complete(transport.dispatch_remote_rx_log(
                {"payload": _channel_packet("Base: our reply", 1235, bytes(range(16))), "observer_id": "AB" * 32}))
            loop.run_until_complete(transport.dispatch_remote_rx_log(
                {"payload": _channel_packet("Bob: elsewhere", 1236, bytes(16)), "observer_id": "AB" * 32}))
            # The radio hears the same message: it gets the same id, so the app keeps only one.
            channel_callback = next(
                cb for (etype, cb) in transport._mc.subscribed if etype == self._event_cls.CHANNEL_MSG_RECV
            )
            loop.run_until_complete(channel_callback(self._stub_event(
                self._event_cls.CHANNEL_MSG_RECV, {"text": "Alice: hello there", "channel_idx": 0, "sender_timestamp": 1234})))
        finally:
            loop.close()

        self.assertEqual(len(received), 2)
        observed, heard = received
        self.assertEqual((observed.source, heard.source), ("mqtt", "radio"))
        self.assertEqual(
            (observed.channel_index, observed.text, observed.sender_label, observed.to_id),
            (0, "hello there", "Alice", None),
        )
        self.assertEqual(observed.packet_id, heard.packet_id)
        raw = observed.raw_packet
        self.assertEqual((raw["text"], raw["sender_timestamp"], raw["path"], raw["path_len"], raw["path_hash_mode"]),
                         ("Alice: hello there", 1234, "b1c2", 2, 0))
        self.assertEqual((raw["network"], raw["observer_id"], raw["observer_name"], raw["snr"]), ("LetsMesh", "AB" * 32, "Hill", 4.0))

    def test_an_observers_reception_reported_twice_is_dropped(self):
        received: list = []

        async def listener(payload):
            received.append(payload)

        transport = self._make_transport()
        transport.add_remote_rx_log_listener(listener)
        packet = "1500AABB"
        decoded = {"hash": "C9E77EA8831F0FBA", "path": []}  # 1500AABB's hash

        async def scenario():
            # The same observer uploads to MeshMapper and LetsMesh.
            await transport.dispatch_remote_rx_log({"payload": packet, "observer_id": "AB" * 32, "network": "MeshMapper"})
            await transport.dispatch_remote_rx_log({"payload": packet, "observer_id": "AB" * 32, "network": "LetsMesh"})
            # Another observer heard it too.
            await transport.dispatch_remote_rx_log({"payload": packet, "observer_id": "CD" * 32, "network": "LetsMesh"})
            # Metadata first (live feed), then the bytes: the bytes still count; metadata again doesn't.
            await transport.dispatch_remote_rx_log({"decoded": decoded, "observer_id": "EF" * 32})
            await transport.dispatch_remote_rx_log({"payload": packet, "observer_id": "EF" * 32})
            await transport.dispatch_remote_rx_log({"decoded": decoded, "observer_id": "EF" * 32})

        asyncio.run(scenario())
        self.assertEqual(
            [(item["observer_id"][:2], item.get("network"), "payload" in item) for item in received],
            [("AB", "MeshMapper", True), ("CD", "LetsMesh", True), ("EF", None, False), ("EF", None, True)],
        )

    def test_radio_stats_use_meshcoretomqtt_names_and_skip_what_fails(self):
        transport = self._make_transport()

        async def command(name, *args, **kwargs):
            if name == "get_stats_radio":
                raise RadioCommandError("the radio's firmware doesn't support this")
            if name == "get_stats_core":
                return {"battery_mv": 4100, "errors": 0}
            return {"recv": 12, "sent": 3, "flood_rx": 9}

        transport.command = command

        self.assertEqual(
            asyncio.run(transport.radio_stats()),
            {"battery_mv": 4100, "debug_flags": 0, "packets_received": 12, "packets_sent": 3},
        )

    def test_sign_with_device_returns_signature_bytes(self):
        transport = self._make_transport()
        loop = asyncio.new_event_loop()
        try:
            loop.run_until_complete(transport.connect(loop, _noop_callback))
            signature = loop.run_until_complete(transport.sign_with_device(b"header.payload"))
        finally:
            loop.close()

        self.assertEqual(signature, b"\x01" * 64)
        self.assertEqual(transport._mc.commands.signed, b"header.payload")
        self.assertEqual(transport.device_self_info["public_key"], "deadbeefdeadbeef0000")

    def _stub_event(self, event_type, payload):
        from meshcore import EventType  # noqa: F401 — ensures stub is active

        class _Evt:
            def __init__(self, t, p):
                self.type = t
                self.payload = p

        return _Evt(event_type, payload)


async def _noop_callback(_event):
    return None


def _channel_packet(text: str, timestamp: int, secret: bytes, path: list[str] = ()) -> str:
    """A flooded GRP_TXT packet: hash(1) || HMAC(2) || AES-128-ECB(timestamp, flags, text)."""
    import hashlib
    import hmac

    from Crypto.Cipher import AES

    plain = timestamp.to_bytes(4, "little") + b"\x00" + text.encode("utf-8")
    plain += b"\x00" * (-len(plain) % 16)
    ciphertext = AES.new(secret, AES.MODE_ECB).encrypt(plain)
    mac = hmac.new(secret, ciphertext, hashlib.sha256).digest()[:2]
    return f"{(5 << 2) | 1:02X}{len(path):02X}" + "".join(path) + (hashlib.sha256(secret).digest()[:1] + mac + ciphertext).hex()


if __name__ == "__main__":
    unittest.main()
