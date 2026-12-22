# SPDX-License-Identifier: GPL-3.0-or-later

import importlib.machinery
import importlib.util
import json
from dataclasses import replace
import os
from pathlib import Path
import subprocess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import grpc
import protocol

ROOT = Path(__file__).resolve().parents[1]
loader = importlib.machinery.SourceFileLoader("lhm_device", str(ROOT / "lhm-device"))
spec = importlib.util.spec_from_loader(loader.name, loader)
bridge = importlib.util.module_from_spec(spec)
loader.exec_module(bridge)


def tree(*sensors, hardware_name="NVIDIA GeForce RTX 3090"):
    return {"Children": [{"Children": [{
        "HardwareId": "/gpu-nvidia/0", "Text": hardware_name,
        "Children": [{"Children": [
            {"SensorId": f"/gpu-nvidia/0/{source}", "RawValue": value}
            for source, value in sensors
        ]}],
    }]}]}


class DeviceTests(unittest.TestCase):
    def setUp(self):
        self.config = bridge.Config.load(ROOT / "config.example.toml")
        self.request = protocol.DeviceRequest(device_id=self.config.device_id)
        self.service = bridge.DeviceService(self.config)

    def test_native_values_and_explicit_zero(self):
        sample = bridge.make_status(tree(
            ("fan/1", "0 RPM"), ("control/1", "0,0 %"),
            ("fan/2", "1280 RPM"), ("control/2", "41.5 %"),
            ("temperature/0", "49,2 °C"), ("power/0", "23,1 W"),
            ("clock/0", "210,0 MHz"),
        ), self.config)
        values = {item.id: item for item in sample.status}
        self.assertTrue(values["fan1"].speed.HasField("rpm"))
        self.assertTrue(values["fan1"].speed.HasField("duty"))
        self.assertEqual(values["fan1"].speed.rpm, 0)
        self.assertEqual(values["fan1"].speed.duty, 0)
        self.assertEqual(values["fan2"].speed.rpm, 1280)
        self.assertEqual(values["fan2"].speed.duty, 41.5)
        self.assertEqual(values["gpu_core_temp"].temp, 49.2)
        self.assertEqual(values["gpu_package"].watts, 23.1)
        self.assertEqual(values["gpu_core_clock"].mhz, 210)

    def test_partial_absent_and_ambiguous_values(self):
        sample = bridge.make_status(tree(
            ("fan/1", "-"), ("control/1", "25,0 %"),
            ("temperature/0", "50 °F"), ("power/0", "1 W"), ("power/0", "2 W"),
        ), self.config)
        self.assertEqual([item.id for item in sample.status], ["fan1"])
        self.assertFalse(sample.status[0].speed.HasField("rpm"))
        self.assertEqual(sample.status[0].speed.duty, 25)

    def test_rejects_wrong_adapter_and_empty_telemetry(self):
        with self.assertRaisesRegex(ValueError, "not found"):
            bridge.make_status(tree(("fan/1", "50 RPM"), hardware_name="Other"), self.config)
        with self.assertRaisesRegex(ValueError, "no usable readings"):
            bridge.make_status(tree(), self.config)

    def test_offline_start_retry_and_recovery(self):
        stop = Mock()
        stop.is_set.side_effect = [False] * 4 + [True]
        sample = bridge.make_status(tree(("power/0", "38 W")), self.config)
        observed = []

        def observe(delay):
            payload = self.service._status(self.request, None)
            observed.append((delay, protocol.StatusResponse.FromString(payload)))

        stop.wait.side_effect = observe
        self.assertEqual(self.service._status(self.request, None), b"")
        with patch.object(bridge, "fetch", side_effect=[
            OSError("no route"), sample, ValueError("invalid JSON"), sample,
        ]), self.assertLogs(level="INFO"):
            self.service.poll(stop)
        self.assertEqual([(delay, len(reply.status)) for delay, reply in observed],
                         [(2, 0), (2, 1), (2, 0), (2, 1)])
        self.assertEqual(observed[-1][1].status[0].watts, 38)

    def test_confirmed_shutdown_reports_only_live_host_cooling_input(self):
        source = bridge.HostTemperature("amdgpu", "edge")
        fallback = bridge.VmFallback("gaming", "gpu_core_temp", (source,))
        config = replace(self.config, vm_fallback=fallback)
        with patch.object(bridge, "guest_state", return_value="off"), patch.object(
                bridge, "host_temperature", return_value=43), patch.object(bridge, "fetch") as fetch:
            status, state = bridge.Sampler(config).sample()
        fetch.assert_not_called()
        self.assertEqual(state, "host fallback")
        self.assertEqual([(item.id, item.temp) for item in status.status], [("airflow_temp", 43)])
        self.assertIn("airflow_temp", bridge.DeviceService(config).devices.devices[0].info.temps)

    def test_plugin_start_while_guest_is_running_never_grants_grace(self):
        config = replace(self.config, vm_fallback=bridge.VmFallback(
            "gaming", "gpu_core_temp", (bridge.HostTemperature("amdgpu", "edge"),)))
        status = bridge.make_status(tree(("temperature/0", "66 °C")), config)
        partial = bridge.make_status(tree(("power/0", "300 W")), config)
        sampler = bridge.Sampler(config)
        with patch.object(bridge, "guest_state", return_value="running"), patch.object(
                bridge, "host_temperature") as host, patch.object(
                bridge, "fetch", side_effect=[status, partial, OSError("no route")]):
            self.assertEqual([item.temp for item in sampler.sample()[0].status], [66, 66])
            self.assertEqual([item.id for item in sampler.sample()[0].status], ["gpu_package"])
            with self.assertRaisesRegex(OSError, "no route"):
                sampler.sample()
        host.assert_not_called()

    def test_guest_start_bridges_missing_telemetry_until_first_core_reading(self):
        config = replace(self.config, vm_fallback=bridge.VmFallback(
            "gaming", "gpu_core_temp", (bridge.HostTemperature("amdgpu", "edge"),)))
        service = bridge.DeviceService(config)
        stop = Mock()
        stop.is_set.side_effect = [False] * 6 + [True]
        reported = []
        stop.wait.side_effect = lambda _: reported.append(protocol.StatusResponse.FromString(
            service._status(self.request, None)))
        resumed = bridge.make_status(tree(("temperature/0", "66 °C")), config)
        partial = bridge.make_status(tree(("power/0", "30 W")), config)
        with patch.object(bridge, "guest_state", side_effect=["off"] + ["running"] * 5), patch.object(
                bridge, "host_temperature", return_value=43), patch.object(
                bridge, "fetch", side_effect=[
                    OSError("booting"), partial, resumed,
                    bridge.make_status(tree(("power/0", "30 W")), config), OSError("link down"),
                ]), self.assertLogs():
            service.poll(stop)
        self.assertEqual(
            [[item.id for item in reply.status] for reply in reported],
            [["airflow_temp"], ["airflow_temp"], ["gpu_package", "airflow_temp"],
             ["gpu_core_temp", "airflow_temp"], ["gpu_package"], []],
        )
        self.assertEqual([reported[i].status[-1].temp for i in range(4)], [43, 43, 43, 66])

    def test_grace_expires_without_telemetry_and_rearms_after_shutdown(self):
        config = replace(self.config, vm_fallback=bridge.VmFallback(
            "gaming", "gpu_core_temp", (bridge.HostTemperature("amdgpu", "edge"),), 5))
        sampler = bridge.Sampler(config)
        with patch.object(bridge, "guest_state", side_effect=[
                "off", "running", "running", "running", "off", "running",
        ]), patch.object(bridge, "host_temperature", return_value=43), patch.object(
                bridge, "fetch", side_effect=OSError("no route")), patch.object(bridge, "now") as now:
            now.return_value = 10
            self.assertEqual(sampler.sample()[1], "host fallback")
            self.assertEqual(sampler.sample()[1], "host startup fallback")
            now.return_value = 14
            self.assertEqual(sampler.sample()[1], "host startup fallback")
            now.return_value = 15
            with self.assertRaisesRegex(OSError, "no route"):
                sampler.sample()
            self.assertEqual(sampler.sample()[1], "host fallback")
            self.assertEqual(sampler.sample()[1], "host startup fallback")

    def test_unknown_guest_state_cancels_grace_and_zero_disables_it(self):
        fallback = bridge.VmFallback(
            "gaming", "gpu_core_temp", (bridge.HostTemperature("amdgpu", "edge"),))
        for seconds, running_states in [
                (0, ["running"]),
                (60, ["unknown", "running"]),
        ]:
            sampler = bridge.Sampler(replace(self.config, vm_fallback=replace(
                fallback, startup_grace_seconds=seconds)))
            states = ["off", "running", *running_states] if seconds else ["off", *running_states]
            with patch.object(bridge, "guest_state", side_effect=states), patch.object(
                    bridge, "host_temperature", return_value=43), patch.object(
                    bridge, "fetch", side_effect=OSError("no route")):
                self.assertEqual(sampler.sample()[1], "host fallback")
                if seconds:
                    self.assertEqual(sampler.sample()[1], "host startup fallback")
                for _ in running_states:
                    with self.assertRaises(OSError):
                        sampler.sample()

    def test_status_stops_serving_startup_fallback_at_deadline(self):
        config = replace(self.config, vm_fallback=bridge.VmFallback(
            "gaming", "gpu_core_temp", (bridge.HostTemperature("amdgpu", "edge"),), 1))
        service = bridge.DeviceService(config)
        stop = Mock()
        stop.is_set.side_effect = [False, False, True]
        with patch.object(bridge, "now", return_value=10) as now, patch.object(
                bridge, "guest_state", side_effect=["off", "running"]), patch.object(
                bridge, "host_temperature", return_value=43), patch.object(
                bridge, "fetch", side_effect=OSError("no route")), self.assertLogs():
            service.poll(stop)
            self.assertTrue(service._status(self.request, None))
            now.return_value = 11
            self.assertEqual(service._status(self.request, None), b"")

    def test_shutdown_notice_holds_last_gpu_temp_for_only_its_remaining_lifetime(self):
        with TemporaryDirectory() as tmp:
            notice = Path(tmp) / "shutdown.notice"
            config = replace(self.config, vm_fallback=bridge.VmFallback(
                "gaming", "gpu_core_temp", (bridge.HostTemperature("amdgpu", "edge"),),
                shutdown_notice_path=str(notice)))
            sampler = bridge.Sampler(config)
            gpu = bridge.make_status(tree(("temperature/0", "66 °C")), config)
            with patch.object(bridge, "guest_state", side_effect=[
                    "running", "running", "running", "running", "off",
            ]), patch.object(bridge, "host_temperature", return_value=43), patch.object(
                    bridge, "fetch", side_effect=[gpu] + [OSError("no route")] * 3), patch.object(
                    bridge.time, "time", return_value=100) as wall_clock, patch.object(
                    bridge, "now", return_value=20):
                notice.write_text("shutdown")
                os.utime(notice, (99, 99))
                self.assertEqual(sampler.sample()[1], "guest telemetry")
                with self.assertRaises(OSError):
                    sampler.sample()
                os.utime(notice, (105, 105))
                wall_clock.return_value = 110
                status, source = sampler.sample()
                self.assertEqual(source, "host shutdown fallback")
                self.assertEqual([(item.id, item.temp) for item in status.status],
                                 [("airflow_temp", 66)])
                self.assertEqual(sampler.sample_deadline, 45)
                wall_clock.return_value = 135
                with self.assertRaises(OSError):
                    sampler.sample()
                self.assertEqual(sampler.sample()[0].status[0].temp, 43)

    def test_retry_backoff_checks_for_poweroff_without_fetching(self):
        config = replace(self.config, vm_fallback=bridge.VmFallback(
            "gaming", "gpu_core_temp", (bridge.HostTemperature("amdgpu", "edge"),)))
        service = bridge.DeviceService(config)
        stop = Mock()
        stop.wait.return_value = False
        with patch.object(bridge, "guest_state", side_effect=["running", "off"]), patch.object(
                bridge, "fetch") as fetch:
            service.wait_for_retry(stop, 15)
        self.assertEqual([call.args[0] for call in stop.wait.call_args_list], [2, 2])
        fetch.assert_not_called()

    def test_only_successful_known_libvirt_states_qualify(self):
        for returncode, output, expected in [
                (0, b"shut off\n", "off"), (0, b"paused\n", "unknown"),
                (0, b"running\n", "running"), (1, b"shut off\n", "unknown")]:
            with self.subTest(output=output, returncode=returncode), patch.object(
                    bridge.subprocess, "run", return_value=Mock(
                        returncode=returncode, stdout=output)) as run:
                self.assertEqual(bridge.guest_state("gaming"), expected)
                self.assertIn("--readonly", run.call_args.args[0])
        with patch.object(bridge.subprocess, "run", side_effect=OSError):
            self.assertEqual(bridge.guest_state("gaming"), "unknown")

    def test_host_input_uses_hottest_adjusted_sensor_and_requires_all_inputs(self):
        with TemporaryDirectory() as tmp, patch.object(bridge, "HWMON", Path(tmp)):
            chip = Path(tmp) / "hwmon0"
            chip.mkdir()
            (chip / "name").write_text("amdgpu")
            for number, label, value in [(1, "edge", "42000"), (2, "junction", "76000")]:
                (chip / f"temp{number}_label").write_text(label)
                (chip / f"temp{number}_input").write_text(value)
            sources = (bridge.HostTemperature("amdgpu", "edge"),
                       bridge.HostTemperature("amdgpu", "junction", -10))
            self.assertEqual(bridge.host_temperature(sources), 66)
            (chip / "temp2_input").unlink()
            with self.assertRaisesRegex(ValueError, "junction unavailable"):
                bridge.host_temperature(sources)

    def test_snapshot_expires_and_device_metadata_is_available_offline(self):
        self.service.snapshot = (bridge.now() - 30, b"old")
        self.assertEqual(self.service._status(self.request, None), b"")
        device, = self.service.devices.devices
        self.assertEqual(device.id, self.config.device_id)
        self.assertEqual(len(device.info.temps), 3)
        self.assertEqual(set(device.info.channels),
                         {"fan1", "fan2", "gpu_package", "gpu_core_clock", "gpu_memory_clock"})
        self.assertFalse(device.info.channels["fan1"].speed_options.fixed_enabled)

    def test_discovery_lifecycle_and_read_only_rpc_surface(self):
        server = Mock()
        self.service.register(server)
        handler, = server.add_generic_rpc_handlers.call_args.args[0]
        handlers = {}

        for method in ("Health", "ListDevices", "InitializeDevice", "Status", "Shutdown",
                       "ResetChannel", "EnableManualFanControl", "FixedDuty", "SpeedProfile"):
            details = Mock()
            details.method = f"/{protocol.SERVICE}/{method}"
            handlers[method] = handler.service(details)

        for method in ("ResetChannel", "EnableManualFanControl", "FixedDuty", "SpeedProfile"):
            self.assertIsNone(handlers[method])
        health = handlers["Health"]
        response = health.unary_unary(health.request_deserializer(b""), None)
        self.assertEqual(protocol.HealthResponse.FromString(
            health.response_serializer(response)).status, 1)
        discovery = handlers["ListDevices"]
        response = discovery.unary_unary(discovery.request_deserializer(b""), None)
        devices = protocol.ListDevicesResponse.FromString(
            discovery.response_serializer(response)).devices
        self.assertEqual(devices[0].name, self.config.name)
        initialize = handlers["InitializeDevice"]
        request = initialize.request_deserializer(self.request.SerializeToString())
        self.assertEqual(initialize.response_serializer(initialize.unary_unary(request, None)), b"")
        context = Mock()
        context.abort.side_effect = RuntimeError("RPC aborted")
        with self.assertRaisesRegex(RuntimeError, "RPC aborted"):
            self.service._status(protocol.DeviceRequest(device_id="other"), context)
        context.abort.assert_called_once_with(grpc.StatusCode.NOT_FOUND, "Unknown device")

    def test_single_read_only_fetch(self):
        result = Mock(returncode=0, stdout=json.dumps(tree(("power/0", "22,3 W"))).encode())
        with patch.object(bridge.subprocess, "run", return_value=result) as run:
            self.assertEqual(bridge.fetch(self.config).status[0].watts, 22.3)
        command, = run.call_args.args
        self.assertEqual(command[:2], ["/usr/bin/curl", "--disable"])
        self.assertEqual(command[-2:], ["--", self.config.url])
        self.assertNotIn("--location", command)
        self.assertNotIn("--data", command)
        self.assertEqual(run.call_args.kwargs["timeout"], self.config.timeout + 1)
        with patch.object(bridge.subprocess, "run", return_value=(
                subprocess.CompletedProcess(command, 28, b"", b"timed out"))):
            with self.assertRaisesRegex(ValueError, "timed out"):
                bridge.fetch(self.config)

    def test_dns_cache_reuses_resolution_and_invalidates_on_error_or_expiry(self):
        cache = bridge.DnsCache(ttl=300)
        ok = Mock(returncode=0, stdout=json.dumps(tree(("power/0", "22,3 W"))).encode())
        infos = [
            (bridge.socket.AF_INET, bridge.socket.SOCK_STREAM, 6, "", ("192.0.2.10", 8085)),
            (bridge.socket.AF_INET6, bridge.socket.SOCK_STREAM, 6, "", ("2001:db8::10", 8085, 0, 0)),
        ]
        with patch.object(bridge, "now", return_value=100) as clock, patch.object(
                bridge.socket, "getaddrinfo", return_value=infos) as getaddrinfo, patch.object(
                bridge.subprocess, "run", return_value=ok) as run:
            bridge.fetch(self.config, cache)
            clock.return_value = 250
            bridge.fetch(self.config, cache)
            self.assertEqual(getaddrinfo.call_count, 1)
            command, = run.call_args.args
            self.assertIn("--resolve", command)
            idx = command.index("--resolve")
            self.assertEqual(command[idx + 1], "windows-vm.lan:8085:192.0.2.10,[2001:db8::10]")
            clock.return_value = 401
            bridge.fetch(self.config, cache)
            self.assertEqual(getaddrinfo.call_count, 2)
        with patch.object(bridge, "now", return_value=450), patch.object(
                bridge.socket, "getaddrinfo", return_value=infos) as getaddrinfo, patch.object(
                bridge.subprocess, "run", side_effect=[
                    subprocess.CompletedProcess([], 28, b"", b"timed out"), ok,
                ]):
            with self.assertRaisesRegex(ValueError, "timed out"):
                bridge.fetch(self.config, cache)
            bridge.fetch(self.config, cache)
            self.assertEqual(getaddrinfo.call_count, 1)

    def test_dns_cache_skips_ip_literals(self):
        cache = bridge.DnsCache(ttl=300)
        with patch.object(bridge.socket, "getaddrinfo") as getaddrinfo:
            self.assertIsNone(cache.resolve("http://192.0.2.10:8085/data.json"))
            self.assertIsNone(cache.resolve("http://[2001:db8::10]:8085/data.json"))
        getaddrinfo.assert_not_called()


if __name__ == "__main__":
    unittest.main()
