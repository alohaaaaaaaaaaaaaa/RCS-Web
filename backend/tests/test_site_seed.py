import shutil
import subprocess
import xml.etree.ElementTree as ET
from pathlib import Path

import pytest


@pytest.mark.skipif(shutil.which("sed") is None, reason="The seed filter runs on POSIX hosts")
def test_site_seed_keeps_demo_map_without_vehicles() -> None:
    seed = Path(__file__).resolve().parents[2] / "deploy/kernel/seed"
    demo = seed / "Demo-01.xml"
    site = ET.fromstring(subprocess.check_output(["sed", "-f", seed / "site-model.sed", demo]))

    expected = ET.parse(demo).getroot()
    vehicles = expected.findall("vehicle")
    assert vehicles
    for vehicle in vehicles:
        expected.remove(vehicle)

    assert not site.findall(".//vehicle")
    assert ET.tostring(site) == ET.tostring(expected)
