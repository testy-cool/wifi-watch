import unittest

from wifi_watch.cli import UsbDevice, format_usb_device, normalize_matches


class CliTests(unittest.TestCase):
    def test_normalize_matches(self) -> None:
        self.assertEqual(normalize_matches(["2357:0138", " 1532:009C "]), {"2357:0138", "1532:009c"})

    def test_format_usb_device(self) -> None:
        device = UsbDevice(
            bus_id="2-3",
            vendor_product="2357:0138",
            product="802.11ac NIC",
            speed="5000",
            power_control="on",
            path="/sys/bus/usb/devices/2-3",
        )
        self.assertEqual(format_usb_device(device), "2-3 2357:0138 802.11ac NIC speed=5000 power=on")


if __name__ == "__main__":
    unittest.main()
