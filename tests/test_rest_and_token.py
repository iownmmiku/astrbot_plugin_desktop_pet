"""Slower decay while resting, sleeping through the night, and token protection."""

import asyncio
from datetime import datetime, timedelta, timezone
import types
import unittest
from unittest.mock import patch
import test_plugin as base

plugin_module = base.plugin_module
STATS = tuple(plugin_module.DECAY_PER_MIN)
CST = timezone(timedelta(hours=8))


class SavedConfig(dict):
    """Behaves like AstrBotConfig: a dict that can write itself to disk."""

    def __init__(self, *args, fail=False, **kwargs):
        super().__init__(*args, **kwargs)
        self.fail, self.saved = fail, []

    def save_config(self):
        if self.fail:
            raise PermissionError("read-only")
        self.saved.append(dict(self))


class RestTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = base.PluginHTTPTests.asyncTearDown
    post = base.PluginHTTPTests.post
    connect = base.PluginHTTPTests.connect

    async def asyncSetUp(self):
        await base.PluginHTTPTests.asyncSetUp(self)
        self.config["enable_state_decay"] = True

    async def pass_minutes(self, minutes):
        for _ in range(int(minutes * 4)):
            await self.plugin._tick_state(.25)

    def stats(self):
        return {key: self.plugin.state[key] for key in STATS}

    async def test_decay_is_slow_without_a_desktop_and_normal_with_one(self):
        await self.pass_minutes(60)
        for key, rate in plugin_module.DECAY_PER_MIN.items():
            self.assertAlmostEqual(self.plugin.state[key], 80 - rate * 60 * .2, delta=.11)
        await self.connect()
        before = self.stats()
        await self.pass_minutes(20)
        for key, rate in plugin_module.DECAY_PER_MIN.items():
            self.assertAlmostEqual(self.plugin.state[key], before[key] - rate * 20, delta=.11)

    async def test_resting_never_drops_below_the_floor_nor_raises_lower_values(self):
        self.plugin.state["mood"] = 12
        await self.pass_minutes(60 * 24)
        self.assertEqual(self.stats(), {"mood": 12, "satiety": 30, "cleanliness": 30, "energy": 30})
        # 主人在线时照常下降，需要照顾。
        await self.connect()
        await self.pass_minutes(20)
        self.assertAlmostEqual(self.plugin.state["satiety"], 20, delta=.11)
        self.assertAlmostEqual(self.plugin.state["mood"], 8, delta=.11)

    async def test_resting_speed_is_configurable(self):
        self.config["rest_decay_percent"] = 0
        await self.pass_minutes(60)
        self.assertEqual(self.stats(), dict.fromkeys(STATS, 80))
        self.config["rest_decay_percent"] = 100
        await self.pass_minutes(20)
        self.assertAlmostEqual(self.plugin.state["satiety"], 70, delta=.11)
        self.config["enable_state_decay"] = False
        before = self.stats()
        await self.pass_minutes(20)
        self.assertEqual(self.stats(), before)

    async def test_a_suspended_computer_does_not_count_as_hours_of_care_missed(self):
        clock, minutes = iter([0.0, 15.0, 8 * 3600.0]), []

        async def tick(value):
            minutes.append(value)
            if len(minutes) == 2:
                raise asyncio.CancelledError

        with patch.object(plugin_module, "time", types.SimpleNamespace(monotonic=lambda: next(clock))), \
                patch.object(plugin_module, "asyncio", types.SimpleNamespace(sleep=lambda _: asyncio.sleep(0))), \
                patch.object(self.plugin, "_tick_state", tick), self.assertRaises(asyncio.CancelledError):
            await self.plugin._decay_loop()
        self.assertEqual(minutes, [.25, 1])

    def at(self, text):
        """Fixes the clock of the plugin at a Shanghai time."""
        moment = datetime.strptime(f"2026-12-23 {text}", "%Y-%m-%d %H:%M").replace(tzinfo=CST).timestamp()
        zones = []
        self.context.get_config = lambda: {"timezone": "Asia/Shanghai"}
        clock = types.SimpleNamespace(time=lambda: moment, monotonic=plugin_module.time.monotonic)
        self.zones = zones
        return patch.multiple(plugin_module, time=clock, ZoneInfo=lambda name: zones.append(name) or CST)

    async def test_sleeps_through_the_night_and_wakes_in_the_morning(self):
        await self.connect()
        self.plugin.state.update(energy=50)
        with self.at("23:30"):
            self.assertEqual((await self.post("/api/action", {"action": "sleep"}))[0], 200)
            await self.pass_minutes(60)
            self.assertEqual((self.plugin.state["is_sleeping"], self.plugin.state["energy"]), (True, 100))
            self.assertEqual(set(self.zones), {"Asia/Shanghai"}, "AstrBot's time zone is used")
        with self.at("06:59"):
            await self.pass_minutes(1)
            self.assertTrue(self.plugin.state["is_sleeping"])
        with self.at("07:00"):
            await self.pass_minutes(1)
            self.assertFalse(self.plugin.state["is_sleeping"])
            self.assertIsNone(self.plugin.state["sleep_started_at"])

    async def test_waits_for_the_desktop_before_waking(self):
        self.plugin.state.update(energy=99, is_sleeping=True)
        with self.at("12:00"):
            await self.pass_minutes(5)
            self.assertTrue(self.plugin.state["is_sleeping"])
            await self.connect()
            await self.pass_minutes(1)
            self.assertFalse(self.plugin.state["is_sleeping"])

    async def test_can_always_be_woken_by_hand_and_the_night_can_be_switched_off(self):
        await self.connect()
        self.plugin.state.update(energy=99, is_sleeping=True)
        with self.at("02:00"):
            self.assertEqual((await self.post("/api/action", {"action": "wake"}))[0], 200)
            self.plugin.state.update(energy=99, is_sleeping=True)
            self.config["night_sleep_hours"] = ""
            await self.pass_minutes(1)
            self.assertFalse(self.plugin.state["is_sleeping"])

    async def test_night_hours_formats_and_missing_time_zone(self):
        parse = plugin_module._parse_hours
        self.assertEqual(parse("22:00-07:00"), (1320, 420))
        self.assertEqual(parse(" 9：30 ～ 18：05 "), (570, 1085))
        for value in ("", None, "22-7", "25:00-07:00", "22:60-07:00", "晚上", 7):
            self.assertIsNone(parse(value), value)
        # 没有 get_config 或没有时区数据时使用系统时间。
        now = datetime.now()
        hour = (now + timedelta(hours=1)).strftime("%H:%M")
        self.config["night_sleep_hours"] = f"{(now - timedelta(hours=1)).strftime('%H:%M')}-{hour}"
        self.assertTrue(self.plugin._is_night())
        self.config["night_sleep_hours"] = f"{hour}-{(now + timedelta(hours=2)).strftime('%H:%M')}"
        self.assertFalse(self.plugin._is_night())


class TokenTests(unittest.IsolatedAsyncioTestCase):
    asyncTearDown = base.PluginHTTPTests.asyncTearDown

    async def asyncSetUp(self):
        await base.PluginHTTPTests.asyncSetUp(self)
        await self.plugin.terminate()

    async def start(self, config):
        """Starts the plugin; records the requested address but really listens on loopback only."""
        hosts, real = [], plugin_module.web.TCPSite
        self.plugin = plugin_module.DesktopPetPlugin(self.context, config)
        with patch.object(plugin_module.web, "TCPSite", side_effect=lambda runner, host, port: hosts.append(host) or real(runner, "127.0.0.1", port)):
            with self.assertLogs("desktop-pet-test", "INFO") as logs:
                await self.plugin.initialize()
        self.base = f"http://127.0.0.1:{self.plugin._runner.addresses[0][1]}"
        self.logs = "\n".join(logs.output)
        return hosts

    async def status(self, **headers):
        async with self.client.get(self.base + "/api/state", headers=headers) as response:
            return response.status

    def settings(self, host, token=""):
        return {**self.config, "ws_host": host, "auth_token": token}

    async def test_external_address_without_token_gets_one_that_is_saved_and_required(self):
        for host in ("0.0.0.0", "", "::", "192.168.1.8", "pet.example.com"):
            with self.subTest(host=host):
                config = SavedConfig(self.settings(host, token="  "))
                self.assertEqual(await self.start(config), [host])
                token = config["auth_token"]
                self.assertGreaterEqual(len(token), 32)
                self.assertEqual(config.saved[-1]["auth_token"], token)
                self.assertNotIn(token, self.logs)
                self.assertIn("连接令牌", self.logs)
                self.assertEqual([await self.status(), await self.status(**{"X-Pet-Token": "wrong"}),
                                  await self.status(**{"X-Pet-Token": token})], [401, 401, 200])
                await self.plugin.terminate()

    async def test_token_that_cannot_be_saved_keeps_the_service_local(self):
        for config in (SavedConfig(self.settings("0.0.0.0"), fail=True), self.settings("0.0.0.0")):
            with self.subTest(type=type(config).__name__):
                self.assertEqual(await self.start(config), ["127.0.0.1"])
                self.assertEqual(config["auth_token"], "")
                self.assertIn("ERROR", self.logs)
                self.assertEqual(await self.status(), 200)
                await self.plugin.terminate()

    async def test_existing_token_is_kept(self):
        config = SavedConfig(self.settings("0.0.0.0", token=" my-token "))
        self.assertEqual(await self.start(config), ["0.0.0.0"])
        self.assertEqual((config["auth_token"], config.saved), (" my-token ", []))
        self.assertEqual([await self.status(), await self.status(**{"X-Pet-Token": "my-token"})], [401, 200])

    async def test_clearing_the_token_does_not_open_a_running_external_service(self):
        config = SavedConfig(self.settings("0.0.0.0", token="my-token"))
        await self.start(config)
        config["auth_token"] = ""
        self.assertEqual(await self.status(), 401)

    async def test_local_service_needs_no_token_except_behind_a_proxy(self):
        config = SavedConfig(self.settings("127.0.0.1"))
        self.assertEqual(await self.start(config), ["127.0.0.1"])
        self.assertEqual((config["auth_token"], config.saved), ("", []))
        self.assertEqual(await self.status(), 200)
        for name in ("X-Forwarded-For", "X-Real-IP", "Forwarded"):
            self.assertEqual(await self.status(**{name: "203.0.113.7"}), 401, name)
            with self.assertRaises(base.aiohttp.WSServerHandshakeError) as refused:
                await self.client.ws_connect(self.base + "/ws", headers={name: "203.0.113.7"})
            self.assertEqual(refused.exception.status, 401)

    def test_loopback_addresses(self):
        for host in ("127.0.0.1", "127.1.2.3", "::1", "localhost", " LocalHost "):
            self.assertTrue(plugin_module._is_loopback(host), host)
        for host in ("", "0.0.0.0", "::", "192.168.1.8", "198.51.100.7", "localhost.example.com", "example.com"):
            self.assertFalse(plugin_module._is_loopback(host), host)


if __name__ == "__main__":
    unittest.main()
