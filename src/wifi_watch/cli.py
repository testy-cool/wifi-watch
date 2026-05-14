from __future__ import annotations

import argparse
import json
import os
import queue
import re
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable

from . import __version__

DEFAULT_KERNEL_PATTERN = (
    r"rtw|8822|wlx|wlan|wifi|usb|razer|bluetooth|disconnect|reset|error|"
    r"-71|-110|tx report|firmware"
)

PING_TIME_RE = re.compile(r"time=([0-9.]+)\s*ms")
PING_SEQ_RE = re.compile(r"icmp_seq=([0-9]+)")


@dataclass
class Event:
    kind: str
    source: str
    message: str
    severity: str = "info"
    value_ms: float | None = None
    timestamp: str | None = None

    def __post_init__(self) -> None:
        if self.timestamp is None:
            self.timestamp = datetime.now(timezone.utc).isoformat()


@dataclass
class UsbDevice:
    bus_id: str
    vendor_product: str
    product: str
    speed: str
    power_control: str
    path: str


def run_text(command: list[str], timeout: float = 3.0) -> str:
    try:
        proc = subprocess.run(
            command,
            check=False,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=timeout,
        )
    except (FileNotFoundError, subprocess.TimeoutExpired):
        return ""
    return proc.stdout.strip()


def command_exists(name: str) -> bool:
    return bool(run_text(["sh", "-c", f"command -v {name}"], timeout=1.0))


def default_route() -> tuple[str | None, str | None]:
    output = run_text(["ip", "route", "show", "default"])
    for line in output.splitlines():
        parts = line.split()
        gateway = None
        iface = None
        if "via" in parts:
            gateway = parts[parts.index("via") + 1]
        if "dev" in parts:
            iface = parts[parts.index("dev") + 1]
        if gateway or iface:
            return iface, gateway
    return None, None


def read_first(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def list_usb_devices(matches: set[str] | None = None) -> list[UsbDevice]:
    devices: list[UsbDevice] = []
    root = Path("/sys/bus/usb/devices")
    for id_vendor in root.glob("*/idVendor"):
        device_dir = id_vendor.parent
        vendor = read_first(device_dir / "idVendor").lower()
        product_id = read_first(device_dir / "idProduct").lower()
        if not vendor or not product_id:
            continue
        vendor_product = f"{vendor}:{product_id}"
        product_name = read_first(device_dir / "product") or "unknown"
        if matches and vendor_product not in matches:
            continue
        devices.append(
            UsbDevice(
                bus_id=device_dir.name,
                vendor_product=vendor_product,
                product=product_name,
                speed=read_first(device_dir / "speed") or "unknown",
                power_control=read_first(device_dir / "power" / "control") or "unknown",
                path=str(device_dir),
            )
        )
    return sorted(devices, key=lambda device: (device.vendor_product, device.bus_id))


def iwconfig_snapshot(iface: str | None) -> str:
    if not iface or not command_exists("iwconfig"):
        return ""
    return run_text(["iwconfig", iface], timeout=3.0)


def emit(
    event_queue: queue.Queue[Event],
    kind: str,
    source: str,
    message: str,
    severity: str = "info",
    value_ms: float | None = None,
) -> None:
    event_queue.put(Event(kind=kind, source=source, message=message, severity=severity, value_ms=value_ms))


def ping_worker(
    name: str,
    target: str,
    interval: float,
    spike_ms: float,
    event_queue: queue.Queue[Event],
    stop_event: threading.Event,
) -> None:
    command = ["ping", "-D", "-O", "-i", str(interval), target]
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        emit(event_queue, "process", name, "ping command not found", "bad")
        return

    emit(event_queue, "status", name, f"started ping to {target}")
    try:
        assert proc.stdout is not None
        while not stop_event.is_set():
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    emit(event_queue, "process", name, f"ping exited with {proc.returncode}", "warn")
                    return
                time.sleep(0.1)
                continue
            line = line.strip()
            if not line or line.startswith("PING "):
                continue
            if "no answer yet" in line.lower():
                seq = PING_SEQ_RE.search(line)
                seq_text = f" icmp_seq={seq.group(1)}" if seq else ""
                emit(event_queue, "loss", name, f"no answer yet{seq_text}: {line}", "bad")
                continue
            time_match = PING_TIME_RE.search(line)
            if not time_match:
                continue
            value_ms = float(time_match.group(1))
            if value_ms >= spike_ms:
                emit(event_queue, "spike", name, f"{value_ms:.1f} ms to {target}: {line}", "bad", value_ms)
    finally:
        stop_process(proc)


def kernel_worker(
    pattern: str,
    event_queue: queue.Queue[Event],
    stop_event: threading.Event,
) -> None:
    if not command_exists("journalctl"):
        emit(event_queue, "process", "kernel", "journalctl command not found", "warn")
        return

    regex = re.compile(pattern, re.IGNORECASE)
    command = ["journalctl", "-k", "-f", "--since", "now", "--no-pager"]
    try:
        proc = subprocess.Popen(
            command,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
        )
    except FileNotFoundError:
        emit(event_queue, "process", "kernel", "journalctl command not found", "warn")
        return

    emit(event_queue, "status", "kernel", "started journalctl kernel watch")
    try:
        assert proc.stdout is not None
        while not stop_event.is_set():
            line = proc.stdout.readline()
            if not line:
                if proc.poll() is not None:
                    emit(event_queue, "process", "kernel", f"journalctl exited with {proc.returncode}", "warn")
                    return
                time.sleep(0.1)
                continue
            line = line.strip()
            if regex.search(line):
                emit(event_queue, "kernel", "kernel", line, "bad")
    finally:
        stop_process(proc)


def usb_snapshot_worker(
    matches: set[str] | None,
    event_queue: queue.Queue[Event],
    stop_event: threading.Event,
    interval: float,
) -> None:
    previous: dict[str, UsbDevice] = {}
    while not stop_event.is_set():
        current = {device.bus_id: device for device in list_usb_devices(matches)}
        for bus_id, device in current.items():
            before = previous.get(bus_id)
            if before is None:
                emit(event_queue, "usb", "usb", format_usb_device(device))
            elif before.speed != device.speed or before.power_control != device.power_control:
                emit(event_queue, "usb", "usb", format_usb_device(device), "warn")
        for bus_id, device in previous.items():
            if bus_id not in current:
                emit(event_queue, "usb", "usb", f"removed {format_usb_device(device)}", "bad")
        previous = current
        stop_event.wait(interval)


def stop_process(proc: subprocess.Popen[str]) -> None:
    if proc.poll() is not None:
        return
    proc.terminate()
    try:
        proc.wait(timeout=2)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=2)


def format_usb_device(device: UsbDevice) -> str:
    return (
        f"{device.bus_id} {device.vendor_product} {device.product} "
        f"speed={device.speed} power={device.power_control}"
    )


def print_event(event: Event, jsonl_file: object | None = None) -> None:
    prefix = {
        "info": "INFO",
        "warn": "WARN",
        "bad": "BAD ",
    }.get(event.severity, event.severity.upper())
    local_time = datetime.now().strftime("%H:%M:%S")
    print(f"[{local_time}] {prefix} {event.kind}/{event.source}: {event.message}", flush=True)
    if jsonl_file is not None:
        jsonl_file.write(json.dumps(asdict(event), sort_keys=True) + "\n")
        jsonl_file.flush()


def normalize_matches(values: Iterable[str]) -> set[str]:
    matches = set()
    for value in values:
        normalized = value.strip().lower()
        if normalized:
            matches.add(normalized)
    return matches


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="wifi-watch",
        description="Monitor local Wi-Fi jitter, USB dongle state, and kernel Wi-Fi/USB errors.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")

    subparsers = parser.add_subparsers(dest="command")
    add_monitor_parser(subparsers.add_parser("monitor", help="Run live monitoring"))
    add_snapshot_parser(subparsers.add_parser("snapshot", help="Print one diagnostic snapshot"))
    return parser


def add_common_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--iface", help="Wi-Fi interface to inspect. Defaults to the default route interface.")
    parser.add_argument("--gateway", help="Router/gateway IP to ping. Defaults to the default route gateway.")
    parser.add_argument("--internet", default="1.1.1.1", help="Internet target to ping. Defaults to 1.1.1.1.")
    parser.add_argument(
        "--usb-match",
        action="append",
        default=["2357:0138", "1532:009c", "0b05:190e"],
        help="USB vendor:product to include in snapshots. Repeatable. Defaults include TP-Link Realtek, Razer, ASUS BT500.",
    )


def add_monitor_parser(parser: argparse.ArgumentParser) -> None:
    add_common_args(parser)
    parser.add_argument("--interval", type=float, default=1.0, help="Ping interval in seconds.")
    parser.add_argument("--spike-ms", type=float, default=50.0, help="Print ping events at or above this latency.")
    parser.add_argument("--duration", type=float, help="Stop after this many seconds.")
    parser.add_argument("--no-kernel", action="store_true", help="Do not follow kernel logs.")
    parser.add_argument("--no-usb", action="store_true", help="Do not poll USB device snapshots.")
    parser.add_argument("--usb-interval", type=float, default=30.0, help="USB snapshot polling interval in seconds.")
    parser.add_argument("--kernel-pattern", default=DEFAULT_KERNEL_PATTERN, help="Regex used to select kernel log lines.")
    parser.add_argument("--jsonl", help="Write all emitted events as JSON Lines.")


def add_snapshot_parser(parser: argparse.ArgumentParser) -> None:
    add_common_args(parser)


def resolve_context(args: argparse.Namespace) -> tuple[str | None, str | None]:
    route_iface, route_gateway = default_route()
    iface = args.iface or route_iface
    gateway = args.gateway or route_gateway
    return iface, gateway


def snapshot(args: argparse.Namespace) -> int:
    iface, gateway = resolve_context(args)
    print(f"wifi-watch {__version__}")
    print(f"default_iface={iface or 'unknown'}")
    print(f"default_gateway={gateway or 'unknown'}")
    print(f"internet_target={args.internet}")
    print()

    matches = normalize_matches(args.usb_match)
    devices = list_usb_devices(matches)
    if devices:
        print("USB devices:")
        for device in devices:
            print(f"  {format_usb_device(device)}")
    else:
        print("USB devices: none matched")
    print()

    iwconfig = iwconfig_snapshot(iface)
    if iwconfig:
        print("iwconfig:")
        print(iwconfig)
    else:
        print("iwconfig: unavailable")

    return 0


def monitor(args: argparse.Namespace) -> int:
    iface, gateway = resolve_context(args)
    if not gateway:
        print("Could not detect default gateway. Pass --gateway explicitly.", file=sys.stderr)
        return 2

    stop_event = threading.Event()
    events: queue.Queue[Event] = queue.Queue()
    jsonl_file = open(args.jsonl, "a", encoding="utf-8") if args.jsonl else None
    threads: list[threading.Thread] = []

    def request_stop(signum: int, _frame: object) -> None:
        emit(events, "status", "main", f"received signal {signum}; stopping", "warn")
        stop_event.set()

    previous_sigint = signal.signal(signal.SIGINT, request_stop)
    previous_sigterm = signal.signal(signal.SIGTERM, request_stop)

    try:
        print(f"wifi-watch {__version__}")
        print(f"iface={iface or 'unknown'} gateway={gateway} internet={args.internet}")
        print(f"spike_threshold={args.spike_ms:.1f}ms interval={args.interval:.1f}s")
        print("Press Ctrl-C to stop.")
        print()

        for name, target in (("gateway", gateway), ("internet", args.internet)):
            thread = threading.Thread(
                target=ping_worker,
                args=(name, target, args.interval, args.spike_ms, events, stop_event),
                daemon=True,
            )
            thread.start()
            threads.append(thread)

        if not args.no_kernel:
            thread = threading.Thread(
                target=kernel_worker,
                args=(args.kernel_pattern, events, stop_event),
                daemon=True,
            )
            thread.start()
            threads.append(thread)

        if not args.no_usb:
            matches = normalize_matches(args.usb_match)
            thread = threading.Thread(
                target=usb_snapshot_worker,
                args=(matches, events, stop_event, args.usb_interval),
                daemon=True,
            )
            thread.start()
            threads.append(thread)

        start = time.monotonic()
        while not stop_event.is_set():
            if args.duration is not None and time.monotonic() - start >= args.duration:
                emit(events, "status", "main", f"duration {args.duration:.0f}s reached")
                stop_event.set()
            try:
                event = events.get(timeout=0.5)
            except queue.Empty:
                continue
            print_event(event, jsonl_file)

        while True:
            try:
                print_event(events.get_nowait(), jsonl_file)
            except queue.Empty:
                break
    finally:
        stop_event.set()
        for thread in threads:
            thread.join(timeout=2)
        if jsonl_file is not None:
            jsonl_file.close()
        signal.signal(signal.SIGINT, previous_sigint)
        signal.signal(signal.SIGTERM, previous_sigterm)

    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command in (None, "monitor"):
        if args.command is None:
            monitor_parser = argparse.Namespace(
                command="monitor",
                iface=None,
                gateway=None,
                internet="1.1.1.1",
                usb_match=["2357:0138", "1532:009c", "0b05:190e"],
                interval=1.0,
                spike_ms=50.0,
                duration=None,
                no_kernel=False,
                no_usb=False,
                usb_interval=30.0,
                kernel_pattern=DEFAULT_KERNEL_PATTERN,
                jsonl=None,
            )
            return monitor(monitor_parser)
        return monitor(args)
    if args.command == "snapshot":
        return snapshot(args)
    parser.print_help()
    return 2
