# wifi-watch

`wifi-watch` is a small Linux CLI for catching the kind of issue where Wi-Fi audio/video stutters, a USB Wi-Fi dongle resets, or a wireless mouse gets choppy.

It monitors:

- latency and packet loss to your router/gateway
- latency and packet loss to an internet target
- kernel messages for Wi-Fi, USB, Realtek, Razer, Bluetooth, reset, and disconnect errors
- USB device speed and autosuspend state, useful for spotting Wi-Fi dongles still running in USB3/SuperSpeed mode
- optional `iwconfig` signal/link stats

## Install

From this repo:

```bash
python3 -m pip install .
```

For local development:

```bash
python3 -m pip install -e .
```

## Usage

Run the live monitor:

```bash
wifi-watch
```

Take a one-shot snapshot:

```bash
wifi-watch snapshot
```

Monitor for five minutes and write machine-readable events:

```bash
wifi-watch monitor --duration 300 --jsonl wifi-watch.jsonl
```

Use a specific interface or gateway:

```bash
wifi-watch monitor --iface wlx984827a1f52c --gateway 192.168.1.1
```

Watch a specific USB device by vendor/product ID:

```bash
wifi-watch monitor --usb-match 2357:0138 --usb-match 1532:009c
```

## Reading The Output

If `gateway` ping spikes, the problem is local: Wi-Fi, USB dongle, router, interference, or local system load.

If `gateway` is clean but `internet` spikes, the issue is more likely upstream of your LAN.

USB Wi-Fi dongles running at `speed=5000` are in USB3/SuperSpeed mode. That can be useful for throughput, but for some Realtek USB Wi-Fi adapters it can coincide with driver instability or 2.4 GHz receiver interference. `speed=480` means USB2/high-speed mode.

Kernel lines such as these are strong evidence of adapter/USB trouble:

```text
failed to get tx report from firmware
USB disconnect
reset SuperSpeed USB device
usb write fail, status: -71
read register ... failed with -110
```

## Notes

This tool is Linux-only and intentionally dependency-free. It shells out to common system tools such as `ping`, `journalctl`, `ip`, and optionally `iwconfig`.
