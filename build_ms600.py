"""Build the self-contained Linux relay and engineer review kit, locally only."""
from pathlib import Path
from zipfile import ZipFile, ZIP_DEFLATED

import serial
from x30_settings import PC_IP

ROOT = Path(__file__).resolve().parent
VENDOR = Path(serial.__file__).resolve().parent.parent
LICENSE = ROOT / "tools" / "LICENSE-pySerial.txt"
APP = ROOT / "ms600-x30.pyz"
NOTE = "docs/接口与排障.md"
SOURCES = ("ms600_relay.py", "ms600_reader.py", "ms600_rtu.py")


def build():
    with ZipFile(APP, "w", ZIP_DEFLATED) as z:
        z.writestr("__main__.py", "from ms600_relay import main\nraise SystemExit(main())\n")
        z.writestr("x30_settings.py", "PC_IP = " + repr(PC_IP) + "\n")
        for file in SOURCES:
            z.write(ROOT / file, file)
        for name in ("__init__", "serialutil", "serialposix", "serialwin32", "win32"):
            file = "serial/" + name + ".py"
            z.write(VENDOR / file, file)
        z.write(LICENSE, "LICENSE-pySerial.txt")
    with ZipFile(ROOT / "MS600-工程师接入.zip", "w", ZIP_DEFLATED) as z:
        z.write(ROOT / NOTE, NOTE)
        z.write(APP, APP.name)
        z.writestr("source/x30_settings.py", "PC_IP = " + repr(PC_IP) + "\n")
        for file in SOURCES + ("test_ms600_relay.py", "test_ms600_rtu.py"):
            z.write(ROOT / file, "source/" + file)
        z.write(LICENSE, "LICENSE-pySerial.txt")


if __name__ == "__main__":
    build()
