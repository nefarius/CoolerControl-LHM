# LibreHardwareMonitor device for CoolerControl

Display a GPU monitored by [LibreHardwareMonitor](https://github.com/LibreHardwareMonitor/LibreHardwareMonitor)
in Windows as a dedicated CoolerControl device on Linux. The included
configuration matches an NVIDIA GeForce RTX 3090 passed through to a KVM/QEMU
guest.

| Reading | Channels in the example |
| --- | --- |
| Fan speed and duty | Fan 1 and Fan 2, each in RPM and percent |
| Temperature | GPU core, hot spot and memory junction in °C |
| Power | GPU package in watts |
| Clocks | GPU core and memory in MHz |

The bridge makes one HTTP GET to LibreHardwareMonitor's `/data.json` per guest sample.
It sends the latest readings to CoolerControl over a local Unix socket. The
plugin runs as CoolerControl's unprivileged plugin user and exposes monitoring
channels only.

The official Custom Devices plugin handles fan and temperature data. This
plugin uses CoolerControl's device-service API so it can also report watts and
MHz. The v1 API used by CoolerControl 5.1.2 has no native fields for load, VRAM
usage, voltage or PCIe throughput. Those readings remain available in
LibreHardwareMonitor. [Custom Devices documentation](https://gitlab.com/coolercontrol/cc-plugin-custom-device/-/blob/main/README.md)
and [device-service protocol](https://gitlab.com/coolercontrol/cc-plugins/-/tree/main/proto).

## Install on Linux Mint

You need a systemd installation of CoolerControl with device-service support.
The protocol and service setup were checked against CoolerControl 5.1.2.
Use Python 3.11 or newer, the gRPC and Protobuf Python packages, and curl 8.4
or newer. Linux Mint 22.3 provides these packages.

First enable LibreHardwareMonitor's web server in the guest and verify from the
Linux desktop that its `/data.json` URL returns JSON. The bridge expects an
endpoint accessible without credentials. Use the plain HTTP example on a trusted
network. If you have an HTTPS endpoint, use a certificate trusted by the host.

From this project's directory, install the runtime dependencies:

```sh
sudo apt install python3-grpcio python3-protobuf curl
```

For the first install, copy the example to a local `config.toml`, then edit the
`url` and any hardware or sensor IDs that differ. The example uses
`http://windows-vm.lan:8085/data.json`. Keep your local configuration outside
the files you publish.

```sh
cp -n config.example.toml config.toml
editor config.toml
./lhm-device --check
```

Install the manifest, bridge, and configuration:

```sh
plugin_dir=/var/lib/coolercontrol/plugins/lhm-device
sudo install -d -m 755 "$plugin_dir"
sudo install -m 755 lhm-device "$plugin_dir/"
sudo install -m 644 manifest.toml protocol.py "$plugin_dir/"
sudo install -m 644 config.toml "$plugin_dir/config.toml"
sudo systemctl restart coolercontrold
```

CoolerControl starts the service from its manifest. Open **Plugins** and look
for **Read-only GPU telemetry from LibreHardwareMonitor**. Under **Devices**,
look for **NVIDIA GeForce RTX 3090 (Windows VM)**. Compare both fan channels,
temperatures, package power and clocks against LibreHardwareMonitor. A stopped
fan can legitimately read 0 RPM and 0% duty. Compare against LibreHardwareMonitor's
**Value** column. Its **Max** column shows an earlier peak.

## Configure another GPU

In the installed `config.toml`, set `hardware_id` and `hardware_name` to the
GPU node's `HardwareId` and `Text` in the LibreHardwareMonitor JSON. Both
must match so a different adapter occupying the same index is excluded. Each
sensor's `source` is the part of its `SensorId` after the hardware ID and
slash. Fan duty uses a separate `duty` sensor ID under the same adapter.
Choose `rpm`, `temp`, `watts`, or `mhz` for `kind`. Keep `device_id` and
the sensor `id` values stable to preserve CoolerControl's device and channel
associations. Restart `coolercontrold` after changing the configuration.

The default poll interval is two seconds and the timeout is three seconds.
When the VM or web server is offline, the bridge keeps the device registered
and returns an empty status. Missing individual readings are omitted.
CoolerControl can briefly show the last readings during its staleness grace
period. Check **Device Health** for failsafe status if readings have stopped.
The bridge backs off to a maximum 15-second delay between failed attempts and
resumes polling at the configured interval when valid readings return.

When `url` uses a hostname, the bridge caches `socket.getaddrinfo()` results
in memory for 300 seconds and passes the resolved IPv4 and bracketed IPv6
addresses to `curl` with `--resolve`. This avoids a fresh DNS lookup on every
sample when local records have a zero TTL. URLs that already use an IP
literal skip the cache. A `curl` failure or timeout, or a libvirt guest
leaving the `running` state, clears the cache so the next poll resolves
again.

## Use host temperatures while a libvirt guest is off or booting

Fan curves that use a raw VM temperature can run at full speed when
CoolerControl sees a stale sensor. To use host temperatures during an intentional
shutdown, enable the optional `vm_fallback` section in the installed
`config.toml`. This adds **Airflow Temperature (VM-aware)**. Change only the
temperature source of the host fan curves to this sensor. Keep the original GPU
Core source on charts that show the actual GPU temperature.

```toml
[vm_fallback]
domain = "windows-vm"
gpu_temperature = "gpu_core_temp"
startup_grace_seconds = 60
host_temperatures = [
    { chip = "k10temp", label = "Tctl", offset_c = -10 },
    { chip = "amdgpu", label = "edge" },
    { chip = "amdgpu", label = "junction", offset_c = -10 },
    { chip = "amdgpu", label = "mem", offset_c = -5 },
]
```

Set `domain` to the guest's libvirt name or UUID and choose the host sensor
labels from `/sys/class/hwmon`. Each chip and label must identify one reading.
Offsets let host temperatures with different scales drive the same fan curve.
The host input is the maximum of the configured readings after offsets.

The local `virsh` client must be installed, and CoolerControl's plugin user
must be able to query the guest with `virsh --readonly --connect qemu:///system`.
The bridge uses the host input while libvirt confirms the guest is shut off.
After seeing it change from `shut off` to `running`, the bridge continues
using live host temperatures for up to `startup_grace_seconds` while waiting
for the first valid GPU core reading. This defaults to 60 seconds. Set it to
0 to disable the startup grace period. The maximum is 120 seconds.

The first valid GPU core reading ends the grace period immediately. A later
telemetry outage, an expired grace period, or an unavailable host input
leaves CoolerControl's normal fail-safe in effect. An unknown libvirt state
cancels startup grace, and restarting the bridge while the VM is already
running grants no grace. The bridge only publishes real guest readings under
the original GPU sensor IDs.

Restart `coolercontrold` so it discovers the additional sensor. With the VM off,
`lhm-device --check` should report `Using host fallback` and an
`airflow_temp` reading. With the VM running, compare the airflow reading
against the GPU Core sensor.

### Signal an intentional Windows shutdown

Windows can stop LibreHardwareMonitor while libvirt still reports the VM as
running. During an outage, the bridge checks libvirt at the normal poll
interval even as HTTP retries back off. This lets host temperatures take over
promptly once the VM is off.

To cover the earlier part of shutdown, place
[`Shutdown-GamingVm.cmd`](Shutdown-GamingVm.cmd) in a dedicated directory on
an existing VirtioFS share. Set `shutdown_notice_path` under `[vm_fallback]` to
the absolute Linux path to `shutdown.notice` in that directory, as seen by
the plugin service. Restart `coolercontrold` after saving the configuration.
Run the script from inside Windows when shutting down. It writes the notice
and then requests a regular Windows shutdown. Keep the script and notice in
the same directory.

The bridge accepts a notice for up to 30 seconds after it was written and
requires an RTX core reading from before the notice in the current run.
If telemetry stops in that window, the fan curves use the higher of the
last RTX core reading and the live host cooling input. If Windows is still
running and telemetry is still missing after the notice expires, the
normal fail-safe resumes. A shutdown initiated through the Windows Start menu
without a notice follows the normal fail-safe until libvirt reports poweroff.

Give the plugin account read access only to the dedicated notice directory.
For a share under a private home directory, bind-mount that subdirectory
read-only into the plugin's systemd service. For example, use the following
in a drop-in for `cc-plugin-lhm-device.service` and configure
`shutdown_notice_path = "/run/cc-lhm-shutdown/shutdown.notice"`.

```ini
[Service]
BindReadOnlyPaths=/path/to/virtiofs/cc-shutdown:/run/cc-lhm-shutdown
```

CoolerControl 5.2.0 can plot its 100°C fail-safe value for an unavailable raw
GPU temperature and include it in chart statistics. Check the stale-reading
banner when interpreting these samples. The bridge omits unavailable raw
temperatures, and the shutdown notice affects only the VM-aware airflow input.

## Verify and remove

```sh
sudo /var/lib/coolercontrol/plugins/lhm-device/lhm-device --check
journalctl -u cc-plugin-lhm-device -b
/usr/bin/python3 -m unittest discover -s tests -v
```

Run the test command from the project directory. To verify the desktop recovery
path, stop and start the LibreHardwareMonitor web server in the VM and watch the
device in CoolerControl. To verify startup grace, wait for the plugin to log
`Using host fallback` with the VM shut off, then boot the VM and watch for
`Using host startup fallback` followed by `Using guest telemetry`.

To remove the integration, delete `/var/lib/coolercontrol/plugins/lhm-device`
and restart `coolercontrold`. Back up your edited `config.toml` first if you
intend to reuse it.

## Development validation

The example mapping was checked on Linux Mint 22.3 against an actual RTX 3090
response captured from the Windows guest. Local tests cover decimal commas,
two independent fans, explicit zero values, partial readings, offline startup,
retry and recovery, DNS cache reuse, TTL expiry, error invalidation, IPv6
formatting, IP-literal bypass, and the read-only RPC handlers. On Linux Mint,
CoolerControl 5.1.2 registered the device and both fan channels. A live gRPC
check of the installed executable confirmed independent RPM readings while
both fans were spinning under GPU load. `lhm-device --check` also confirmed
live guest telemetry over `--resolve`.

Licensed under GPL-3.0-or-later. See [LICENSE](LICENSE).
