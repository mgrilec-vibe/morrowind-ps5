import pathlib
import subprocess
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SOURCE = ROOT / "source-overlays/openmw/apps/openmw"
FIXTURE = ROOT / "tests/runtime/ps5cpusampler-walker-fixture.cpp"


class CpuSamplerWalkerTests(unittest.TestCase):
    def test_bounded_frame_pointer_candidates(self):
        with tempfile.TemporaryDirectory(prefix="ps5cpusampler-walker-") as directory:
            binary = pathlib.Path(directory) / "walker-fixture"
            subprocess.run([
                "c++", "-std=c++17", "-I", str(SOURCE), str(FIXTURE), "-o", str(binary),
            ], check=True)
            subprocess.run([str(binary)], check=True)


if __name__ == "__main__":
    unittest.main()
