import asyncio
import base64
import json
import unittest

from meshgram.plugin import load_plugin_class
from meshgram.plugins.custom_mqtt import CustomMqttPlugin
from meshgram.plugins.letsmesh import LetsMeshPlugin
from meshgram.plugins.meshmapper import MeshMapperConfig, MeshMapperPlugin
from meshgram.plugins.meshrank import MeshRankPlugin, registration_key
from meshgram.plugins.mqtt_observer import ObserverConfig, ObserverSubscriber, ObserverUploader
from meshgram.settings_schema import SettingsError, validate
from meshgram.status import StatusRegistry

try:
    from test_meshmapper_plugin import PUBKEY_HEX, _FakeMessage, _FakeMqttClient, _FakeTransport, _make_context, _ReasonCode
except ImportError:
    from tests.test_meshmapper_plugin import (
        PUBKEY_HEX,
        _FakeMessage,
        _FakeMqttClient,
        _FakeTransport,
        _make_context,
        _ReasonCode,
    )


def _claims(token: str) -> dict:
    payload = token.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))


class ObserverPluginTestCase(unittest.TestCase):
    plugin_class = None

    def make(self, settings: dict):
        self.clients: list[_FakeMqttClient] = []

        def factory(client_id, transport):
            client = _FakeMqttClient(client_id, transport)
            self.clients.append(client)
            return client

        plugin = self.plugin_class(settings)
        plugin.uploaders = [ObserverUploader(config, client_factory=factory) for config in plugin.configs]
        plugin.subscribers = [ObserverSubscriber(config, client_factory=factory) for config in plugin.subscriber_configs()]
        self.transport = _FakeTransport()
        self.status = StatusRegistry()
        self.context = _make_context()
        self.context.status = self.status
        return plugin

    async def connect(self, plugin, count: int) -> list[_FakeMqttClient]:
        await plugin.on_startup(self.context)
        await plugin.on_mesh_connected(self.transport, self.context)
        for _ in range(20):
            if len(self.clients) >= count:
                break
            await asyncio.sleep(0)
        for client in self.clients:
            client.on_connect(client, None, None, _ReasonCode(0), None)
        return self.clients


class LetsMeshTests(ObserverPluginTestCase):
    plugin_class = LetsMeshPlugin

    def test_registered(self):
        self.assertIs(load_plugin_class("letsmesh"), LetsMeshPlugin)

    def test_settings(self):
        validate({"iata": "YOW", "servers": ["eu"]}, LetsMeshPlugin.settings_schema)
        with self.assertRaises(SettingsError):
            validate({"iata": "YOW", "servers": ["asia"]}, LetsMeshPlugin.settings_schema)
        with self.assertRaises(SettingsError):
            validate({"iata": "YOW", "servers": []}, LetsMeshPlugin.settings_schema)
        self.assertEqual([c.server for c in LetsMeshPlugin({"iata": "yow", "servers": ["EU"]}).configs], ["mqtt-eu-v1.letsmesh.net"])

    def test_uploads_to_both_servers_with_device_signed_tokens(self):
        plugin = self.make({"iata": "yow"})

        async def scenario():
            clients = await self.connect(plugin, 2)
            self.assertEqual(
                [(c.connect_args, c.transport, c.ws_options) for c in clients],
                [
                    (("mqtt-us-v1.letsmesh.net", 443, 60), "websockets", {"path": "/"}),
                    (("mqtt-eu-v1.letsmesh.net", 443, 60), "websockets", {"path": "/"}),
                ],
            )
            for client, audience in zip(clients, ("mqtt-us-v1.letsmesh.net", "mqtt-eu-v1.letsmesh.net")):
                username, token = client.credentials[0]
                self.assertEqual(username, f"v1_{PUBKEY_HEX}")
                self.assertEqual((_claims(token)["aud"], _claims(token)["publicKey"]), (audience, PUBKEY_HEX))
                self.assertEqual(client.published[0][0], f"meshcore/YOW/{PUBKEY_HEX}/status")
                self.assertTrue(client.published[0][3])  # retained
            self.assertEqual(self.status.get("letsmesh_us_publish")["state"], "connected")
            self.assertEqual(self.status.get("letsmesh_eu_publish")["label"], "LetsMesh EU MQTT (publish)")
            self.assertEqual(self.status.get("letsmesh_subscribe")["state"], "disabled")  # no account

            await self.transport.listeners[0]({"payload": "1500AABB"})
            await self.transport.listeners[1]({"payload": "1500AABB"})
            self.assertEqual([c.published[-1][0] for c in clients], [f"meshcore/YOW/{PUBKEY_HEX}/packets"] * 2)

            await plugin.on_shutdown()
            self.assertEqual(self.transport.listeners, [])
            self.assertTrue(all(c.disconnected for c in clients))
            self.assertEqual(self.status.snapshot(), [])

        asyncio.run(scenario())

    def test_subscriber_account_stamps_packets_with_the_network(self):
        plugin = self.make({"iata": "yow", "servers": ["eu"], "subscribe_username": "viewer", "subscribe_password": "pw"})

        async def scenario():
            await self.connect(plugin, 2)
            subscriber = next(c for c in self.clients if "sub_" in c.client_id)
            self.assertEqual(subscriber.connect_args, ("mqtt-eu-v1.letsmesh.net", 443, 60))
            self.assertEqual(subscriber.credentials, [("viewer", "pw")])
            self.assertEqual(subscriber.subscriptions, [("meshcore/YOW/+/packets", 0)])
            subscriber.on_subscribe(subscriber, None, 1, [_ReasonCode(0)], None)
            other = "AB" * 32
            subscriber.on_message(subscriber, None, _FakeMessage(f"meshcore/YOW/{other}/packets", {"raw": "1500AABB", "origin": "Hill"}))
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertEqual(self.transport.remote[0]["network"], "LetsMesh")
            await plugin.on_shutdown()

        asyncio.run(scenario())

    def test_owner_email_and_key_attach_the_observer_to_an_account(self):
        owner = "cd" * 32
        plugin = self.make({"iata": "yow", "servers": ["us"], "owner_email": " Me@Example.com ", "owner_public_key": owner})

        async def scenario():
            with self.assertLogs("meshgram.plugins.mqtt_observer", level="INFO") as logs:
                (client,) = await self.connect(plugin, 1)
            claims = _claims(client.credentials[0][1])
            self.assertEqual((claims["email"], claims["owner"]), ("me@example.com", owner.upper()))
            self.assertEqual(claims["aud"], "mqtt-us-v1.letsmesh.net")
            self.assertTrue(any("owner (email me@example.com" in line for line in logs.output))
            await plugin.on_shutdown()

        asyncio.run(scenario())

    def test_owner_claims_need_verified_tls(self):
        config = ObserverConfig.from_settings({"iata": "YOW", "owner_email": "me@example.com", "tls_verify": False})
        self.assertEqual(config.owner_claims(), {})
        config = ObserverConfig.from_settings({"iata": "YOW", "owner_email": "me@example.com"})
        self.assertEqual(config.owner_claims(), {"email": "me@example.com"})

    def test_owner_settings_are_checked(self):
        validate({"iata": "YOW", "owner_email": "me@example.com", "owner_public_key": "AB" * 32}, LetsMeshPlugin.settings_schema)
        for bad in ({"owner_email": "me"}, {"owner_public_key": "AB"}):
            with self.assertRaises(SettingsError):
                validate({"iata": "YOW", **bad}, LetsMeshPlugin.settings_schema)
            self.assertIsNotNone(LetsMeshPlugin({"iata": "YOW", **bad})._validation_error())
        # MeshMapper takes the same owner claims.
        validate({"iata": "YOW", "owner_email": "me@example.com"}, MeshMapperPlugin.settings_schema)
        self.assertEqual(MeshMapperConfig.from_settings({"iata": "YOW", "owner_email": "me@example.com"}).owner_claims(), {"email": "me@example.com"})

    def test_no_subscriber_account_says_what_letsmesh_offers(self):
        plugin = self.make({"iata": "yow"})

        async def scenario():
            await plugin.on_startup(self.context)
            detail = self.status.get("letsmesh_subscribe")["detail"]
            self.assertIn("LetsMesh team", detail)
            self.assertIn("subscribe_username", detail)

        asyncio.run(scenario())

    def test_missing_region_disables_it(self):
        plugin = self.make({})

        async def scenario():
            await plugin.on_startup(self.context)
            await plugin.on_mesh_connected(self.transport, self.context)
            self.assertEqual(self.clients, [])
            self.assertEqual(self.status.get("letsmesh_us_publish")["state"], "disabled")
            self.assertIn("letsmesh", self.status.get("letsmesh_us_publish")["detail"])

        with self.assertLogs("meshgram.plugins", level="ERROR"):
            asyncio.run(scenario())


class MeshRankTests(ObserverPluginTestCase):
    plugin_class = MeshRankPlugin

    def test_registered(self):
        self.assertIs(load_plugin_class("meshrank"), MeshRankPlugin)

    def test_uploads_anonymously_over_tls(self):
        plugin = self.make({"iata": "yow"})

        async def scenario():
            (client,) = await self.connect(plugin, 1)
            self.assertEqual((client.connect_args, client.transport), (("meshrank.net", 8883, 60), "tcp"))
            self.assertEqual(client.credentials, [])  # known by the public key in its topics
            self.assertEqual(client.ws_options, {})
            self.assertFalse(client.tls["insecure"])
            self.assertEqual(self.transport.signed, [])  # no token to sign
            # MeshRank doesn't retain status documents.
            self.assertFalse(client.will[3])
            self.assertEqual((client.published[0][0], client.published[0][3]), (f"meshcore/YOW/{PUBKEY_HEX}/status", False))
            self.assertEqual(self.status.get("meshrank_publish")["state"], "connected")

            # A radio reconnect keeps the one session.
            await plugin.on_mesh_connected(self.transport, self.context)
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertEqual(len(self.clients), 1)
            await plugin.on_shutdown()

        asyncio.run(scenario())

    def test_registration_key_goes_in_the_topics(self):
        key = "B435F6D5F7896B74C6B995FE221C2C1F"
        plugin = self.make({"iata": "yow", "registration_key": key})

        async def scenario():
            with self.assertLogs("meshgram.plugins.mqtt_observer", level="INFO") as logs:
                (client,) = await self.connect(plugin, 1)
            self.assertEqual(client.credentials, [])  # still anonymous
            self.assertEqual(client.will[0], f"meshrank/uplink/{key}/{PUBKEY_HEX}/status")
            self.assertEqual(client.published[0][0], f"meshrank/uplink/{key}/{PUBKEY_HEX}/status")
            await self.transport.listeners[0]({"payload": "1500AABB"})
            self.assertEqual(client.published[-1][0], f"meshrank/uplink/{key}/{PUBKEY_HEX}/packets")
            # The key stays out of the log and the web app.
            self.assertFalse(any(key in line for line in logs.output))
            self.assertNotIn(key, self.status.get("meshrank_publish")["detail"])
            await plugin.on_shutdown()

        asyncio.run(scenario())

    def test_registration_key_from_a_pasted_topic(self):
        key = "B435F6D5F7896B74C6B995FE221C2C1F"
        self.assertEqual(registration_key(f' "meshrank/uplink/{key}/{{PUBLIC_KEY}}/packets" '), key)
        self.assertEqual(registration_key(f" {key} "), key)
        self.assertEqual(MeshRankPlugin({"iata": "YOW", "registration_key": f"packets = meshrank/uplink/{key}/x"}).configs[0].topic_token, key)
        self.assertIsNotNone(MeshRankPlugin({"iata": "YOW", "registration_key": "a+b"})._validation_error())
        with self.assertRaises(SettingsError):
            validate({"iata": "YOW", "registration_key": "a b"}, MeshRankPlugin.settings_schema)

    def test_old_registration_login_is_ignored(self):
        with self.assertLogs("meshgram.plugins.meshrank", level="WARNING"):
            plugin = self.make({"iata": "yow", "username": "observer-1", "password": "secret"})

        async def scenario():
            (client,) = await self.connect(plugin, 1)
            self.assertEqual(client.credentials, [])
            self.assertEqual(client.published[0][0], f"meshcore/YOW/{PUBKEY_HEX}/status")
            await plugin.on_shutdown()

        asyncio.run(scenario())

    def test_no_subscriber_account_says_what_meshrank_offers(self):
        plugin = self.make({"iata": "yow"})

        async def scenario():
            await plugin.on_startup(self.context)
            self.assertIn("MeshRank's operator", self.status.get("meshrank_subscribe")["detail"])

        asyncio.run(scenario())

    def test_silent_subscription_says_so(self):
        plugin = self.make({"iata": "yow", "subscribe_username": "viewer", "subscribe_password": "pw"})
        plugin.subscribers[0].quiet_seconds = 0.01

        async def scenario():
            await self.connect(plugin, 2)
            subscriber = next(c for c in self.clients if "sub_" in c.client_id)
            with self.assertLogs("meshgram.plugins.mqtt_observer", level="WARNING"):
                subscriber.on_subscribe(subscriber, None, 1, [_ReasonCode(0)], None)
                await asyncio.sleep(0.05)
            entry = self.status.get("meshrank_subscribe")
            self.assertEqual(entry["state"], "connected")
            self.assertIn("no packets", entry["detail"])
            # The first packet clears it.
            other = "AB" * 32
            subscriber.on_message(subscriber, None, _FakeMessage(f"meshcore/YOW/{other}/packets", {"raw": "1500AABB"}))
            self.assertNotIn("no packets", self.status.get("meshrank_subscribe")["detail"])
            await plugin.on_shutdown()

        asyncio.run(scenario())


class CustomMqttTests(ObserverPluginTestCase):
    plugin_class = CustomMqttPlugin
    ZR1RF = {"server": "mqtt.zr1rf.za.net", "username": "meshcoreuser", "password": "pw"}

    @staticmethod
    def split(clients):
        """The uploader's and the subscriber's client (created in no set order)."""
        (uploader,) = [c for c in clients if "sub_" not in c.client_id]
        (subscriber,) = [c for c in clients if "sub_" in c.client_id]
        return uploader, subscriber

    def test_registered(self):
        self.assertIs(load_plugin_class("custom_mqtt"), CustomMqttPlugin)
        self.assertIs(load_plugin_class("custom-mqtt"), CustomMqttPlugin)

    def test_settings(self):
        validate({"iata": "CPT", "servers": {"ZR1RF": self.ZR1RF}}, CustomMqttPlugin.settings_schema)
        for bad in ({"server": ""}, {"port": 1883}, {"server": "x", "transport": "udp"}, {"server": "x", "auth": "basic"}):
            with self.assertRaises(SettingsError):
                validate({"iata": "CPT", "servers": {"A": bad}}, CustomMqttPlugin.settings_schema)
        self.assertEqual(CustomMqttPlugin({"iata": "CPT"}).configs, [])
        self.assertIn("add a server", CustomMqttPlugin({"iata": "CPT"})._validation_error())

    def test_ports_and_logins_default_from_the_rest(self):
        def config(**server):
            (only,) = CustomMqttPlugin({"iata": "CPT", "servers": {"A": {"server": "x", **server}}}).configs
            return only

        self.assertEqual((config().port, config().transport, config().tls, config().auth), (1883, "tcp", False, "none"))
        self.assertEqual(config(tls=True).port, 8883)
        self.assertEqual(config(transport="websockets", tls=True).port, 443)
        self.assertEqual(config(transport="websockets").port, 80)
        self.assertEqual(config(port=2883, tls=True).port, 2883)
        self.assertEqual(config(username="u", password="p").auth, "password")
        # A token login reads only with a subscriber account; an anonymous one reads anonymously.
        self.assertIn("subscriber account", config(auth="token").subscriber_disabled_reason())
        self.assertIsNone(config().subscriber_disabled_reason())
        self.assertIsNone(config(subscribe_username="viewer", subscribe_password="v").subscriber_disabled_reason())

    def test_uploads_and_reads_with_the_same_login(self):
        plugin = self.make({"iata": "cpt", "servers": {"ZR1RF": self.ZR1RF}})

        async def scenario():
            uploader, subscriber = self.split(await self.connect(plugin, 2))
            self.assertEqual((uploader.connect_args, uploader.transport), (("mqtt.zr1rf.za.net", 1883, 60), "tcp"))
            self.assertEqual(uploader.tls, {})  # plain MQTT
            self.assertEqual(uploader.credentials, [("meshcoreuser", "pw")])
            self.assertEqual(self.transport.signed, [])
            self.assertEqual(uploader.published[0][0], f"meshcore/CPT/{PUBKEY_HEX}/status")
            await self.transport.listeners[0]({"payload": "1500AABB"})
            self.assertEqual(uploader.published[-1][0], f"meshcore/CPT/{PUBKEY_HEX}/packets")
            self.assertEqual(self.status.get("mqtt_custom_zr1rf_publish")["label"], "ZR1RF MQTT (publish)")
            self.assertEqual(self.status.get("mqtt_custom_zr1rf_publish")["state"], "connected")

            self.assertEqual((subscriber.connect_args, subscriber.credentials), (("mqtt.zr1rf.za.net", 1883, 60), [("meshcoreuser", "pw")]))
            self.assertEqual(subscriber.subscriptions, [("meshcore/CPT/+/packets", 0)])
            subscriber.on_subscribe(subscriber, None, 1, [_ReasonCode(0)], None)
            self.assertEqual(self.status.get("mqtt_custom_zr1rf_subscribe")["state"], "connected")
            other = "AB" * 32
            subscriber.on_message(subscriber, None, _FakeMessage(f"meshcore/CPT/{other}/packets", {"raw": "1500AABB"}))
            # Our own uploads, read back, are skipped.
            subscriber.on_message(subscriber, None, _FakeMessage(f"meshcore/CPT/{PUBKEY_HEX}/packets", {"raw": "1500AABB"}))
            for _ in range(5):
                await asyncio.sleep(0)
            self.assertEqual([(packet["network"], packet["observer_id"]) for packet in self.transport.remote], [("ZR1RF", other)])

            await plugin.on_shutdown()
            self.assertEqual(self.transport.listeners, [])
            self.assertTrue(uploader.disconnected and subscriber.disconnected)
            self.assertEqual(self.status.snapshot(), [])

        asyncio.run(scenario())

    def test_a_server_without_its_password_is_left_out_alone(self):
        plugin = self.make({
            "iata": "cpt",
            "servers": {"ZR1RF": {"server": "mqtt.zr1rf.za.net", "username": "meshcoreuser"}, "Home": {"server": "10.0.0.2"}},
        })

        async def scenario():
            with self.assertLogs("meshgram.plugins.mqtt_observer", level="ERROR") as logs:
                uploader, subscriber = self.split(await self.connect(plugin, 2))
            self.assertEqual(sum("ZR1RF uploads disabled" in line for line in logs.output), 1)
            for key in ("mqtt_custom_zr1rf_publish", "mqtt_custom_zr1rf_subscribe"):
                self.assertEqual(self.status.get(key)["state"], "disabled")
                self.assertEqual(self.status.get(key)["detail"], "set the password for meshcoreuser")
            # The anonymous one runs, and reads anonymously.
            self.assertEqual([c.connect_args[0] for c in (uploader, subscriber)], ["10.0.0.2", "10.0.0.2"])
            self.assertEqual((uploader.credentials, subscriber.credentials), ([], []))
            self.assertEqual(len(self.transport.listeners), 1)
            self.assertEqual(self.status.get("mqtt_custom_home_publish")["state"], "connected")
            await plugin.on_shutdown()

        asyncio.run(scenario())

    def test_names_that_clash_get_their_own_status(self):
        plugin = CustomMqttPlugin({"iata": "CPT", "servers": {"A b": {"server": "x"}, "a-b": {"server": "y"}}})
        self.assertEqual([c.status_publish for c in plugin.configs], ["mqtt_custom_a_b_publish", "mqtt_custom_a_b_2_publish"])
        self.assertEqual([c.network for c in plugin.configs], ["A b", "a-b"])


class PublishTopicTests(unittest.TestCase):
    def test_wildcards_in_a_publish_topic_are_refused(self):
        for key in ("topic_packets", "topic_status"):
            for topic in ("meshcore/#", "meshcore/+/packets"):
                settings = {"iata": "CPT", "servers": {"Z": {"server": "broker.lan", key: topic}}}
                with self.subTest(key=key, topic=topic):
                    self.assertIn(key, CustomMqttPlugin(settings).configs[0].validation_error())
                    with self.assertRaises(SettingsError):
                        validate(settings, CustomMqttPlugin.settings_schema)

    def test_wildcards_are_fine_in_the_topic_subscribed_to(self):
        settings = {"iata": "CPT", "servers": {"Z": {"server": "broker.lan", "topic_subscribe": "meshcore/#"}}}
        validate(settings, CustomMqttPlugin.settings_schema)
        self.assertIsNone(CustomMqttPlugin(settings).configs[0].validation_error())


class ObserverReportingTests(unittest.IsolatedAsyncioTestCase):
    """What shows that packets are uploaded, not just the status."""

    RX_LOG = {"payload": "0d0001020304", "snr": 5.0, "rssi": -90}

    async def asyncSetUp(self):
        self.clients: list[_FakeMqttClient] = []
        self.transport = _FakeTransport()

        async def radio_stats():
            return {"noise_floor": -110, "rx_air_secs": 42}

        self.transport.radio_stats = radio_stats

        def factory(client_id, transport):
            self.clients.append(_FakeMqttClient(client_id, transport))
            return self.clients[-1]

        config = ObserverConfig(iata="CPT", server="broker.lan", auth="none", tls=False)
        self.status = StatusRegistry()
        self.uploader = ObserverUploader(config, client_factory=factory, status=self.status)
        await self.uploader.on_device_connected(self.transport)
        for _ in range(10):
            await asyncio.sleep(0)
        self.client = self.clients[0]
        self.client.on_connect(self.client, None, None, _ReasonCode(0), None)

    async def asyncTearDown(self):
        await self.uploader.stop()

    def _detail(self) -> str:
        return self.status.get("mqtt_publish")["detail"]

    async def test_online_status_carries_radio_stats_and_offline_does_not(self):
        _, status, _, _ = self.client.published[0]
        self.assertEqual(status["stats"], {"noise_floor": -110, "rx_air_secs": 42})
        self.assertNotIn("stats", self.uploader.build_status("offline"))

    async def test_reports_packets_published(self):
        await self.uploader.handle_rx_log(self.RX_LOG)
        self.uploader._report_packets()
        self.assertIn("1 of 1 packets published", self._detail())

    async def test_failed_publish_is_not_counted(self):
        class Refused:
            rc = 4

        self.client.publish = lambda *args, **kwargs: Refused()
        with self.assertLogs("meshgram.plugins.mqtt_observer", "WARNING"):
            await self.uploader.handle_rx_log(self.RX_LOG)
        self.uploader._report_packets()
        self.assertIn("0 of 1 packets published", self._detail())

    async def test_warns_once_when_the_radio_delivers_nothing(self):
        with self.assertLogs("meshgram.plugins.mqtt_observer", "WARNING"):
            self.uploader._report_packets()
        with self.assertNoLogs("meshgram.plugins.mqtt_observer", "WARNING"):
            self.uploader._report_packets()
        self.assertIn("no packets from the radio", self._detail())


if __name__ == "__main__":
    unittest.main()
