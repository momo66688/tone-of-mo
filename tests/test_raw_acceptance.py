import os
import stat
import struct
import tempfile
import unittest
from pathlib import Path

from PIL import Image
import verify_pixelcake as verify


class RawAcceptanceTests(unittest.TestCase):
    def test_metrics_measure_every_pixel_and_control_for_wb(self):
        with tempfile.TemporaryDirectory() as temp:
            p = Path(temp)
            def measure(name, colors):
                image = Image.new("RGB", (2, 1))
                image.putdata(colors)
                image.save(p / name)
                return verify.pixel_summary(p / name)
            base = measure("zero.png", [(40, 40, 40), (80, 80, 80)])
            exposure = measure("exposure.png", [(80, 80, 80), (160, 160, 160)])
            warm = measure("warm.png", [(48, 40, 32), (96, 80, 64)])
            combo = measure("both.png", [(96, 80, 64), (192, 160, 128)])
            self.assertEqual(base["mean_rgb"], [60.0] * 3)
            self.assertTrue(verify.compare_pixels(base, combo, exposure, warm)["passed"])
            self.assertFalse(verify.compare_pixels(base, exposure, exposure, base)["passed"])
            self.assertFalse(verify.compare_pixels(base, warm, base, warm)["passed"])

    def test_fixture_listing_hashes_only_named_files_and_detects_sidecars(self):
        with tempfile.TemporaryDirectory() as temp:
            directory = Path(temp)
            names = ["land.CR3", "port.CR3"]
            for name in names:
                (directory / name).write_bytes(b"fixture")
                (directory / name).chmod(stat.S_IREAD)
            try:
                before = verify.snapshot(directory, names)
                self.assertTrue(all(entry["readonly"] for entry in before.values()))
                (directory / "extra.xmp").write_text("unwanted")
                after = verify.snapshot(directory, names)
                self.assertEqual(before["land.CR3"], after["land.CR3"])
                self.assertNotIn("sha256", after["extra.xmp"])
                self.assertNotEqual(before, after)
            finally:
                for name in names:
                    (directory / name).chmod(stat.S_IWRITE)

    def test_reads_orientation_tag_from_cr3_metadata_not_embedded_jpeg(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "orientation.CR3"
            def box(kind, data):
                return struct.pack(">I4s", len(data) + 8, kind) + data
            def tagged(orientation):
                return (b"II" + struct.pack("<HIH", 42, 8, 1)
                        + struct.pack("<HHIH", 274, 3, 1, orientation) + bytes(6))
            path.write_bytes(box(b"moov",box(b"uuid", bytes(16) + box(b"CMT1", tagged(6))))
                             + box(b"mdat", box(b"CMT1", tagged(1))))
            self.assertEqual(verify.cr3_orientation(path), 6)

