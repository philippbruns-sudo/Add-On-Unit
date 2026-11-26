"""Aufbau eines Controllers mit Mock-Hardware fuer die Tests."""
import sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from addonunit import config as cfgmod
from addonunit.controller import Controller
from addonunit.hardware.mock import MockHardware
from addonunit.store import Store


def build(tmpdir: str, **overrides):
    cfg = cfgmod.load(None)
    cfg["storage"]["database"] = tmpdir + "/t.db"
    for key, value in overrides.items():
        cfg[key].update(value)
    store = Store(cfg["storage"]["database"])
    hw = MockHardware(verbose=False)
    hw.start()
    return Controller(cfg, hw, store), store
