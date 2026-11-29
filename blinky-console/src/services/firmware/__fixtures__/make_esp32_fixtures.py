"""ESP32-S3 write-plan vectors for the web flasher (esp32Image.ts): a synthetic merged image and
the regions blinky-server's own hosttools/esp32_flash.py write_plan() writes of it, in both modes,
so the browser's port is checked against the server's code, not against itself.

The image is stored as chunks over 0xFF fill (an 8 MB release image is mostly padding).

Manual only, never run by CI or the build. Regenerate from the repo root:
  F=blinky-console/src/services/firmware/__fixtures__; python $F/make_esp32_fixtures.py $F
"""
import hashlib, json, random, struct, sys
from pathlib import Path
sys.path.insert(0, "blinky-server/hosttools")
import esp32_flash

out = Path(sys.argv[1])
rng = random.Random(4321)
SIZE = 0x40000


def rand(n):
    return bytes(rng.randrange(256) for _ in range(n))


def esp_image(n):
    b = bytearray(rand(n))
    b[0] = 0xE9
    struct.pack_into("<H", b, 12, esp32_flash.ESP32S3_CHIP_ID)
    return bytes(b)


def entry(ptype, sub, off, size, label):
    return struct.pack("<2sBBII16sI", b"\xaa\x50", ptype, sub, off, size, label.encode(), 0)


table = b"".join([
    entry(1, 0x02, 0x9000, 0x5000, "nvs"),
    entry(1, 0x00, 0xE000, 0x2000, "otadata"),
    entry(0, 0x10, 0x10000, 0x10000, "app0"),
    entry(0, 0x11, 0x20000, 0x10000, "app1"),
    entry(1, 0x82, 0x30000, 0x10000, "spiffs"),
]) + b"\xeb\xeb" + b"\xff" * 14 + bytes(16)  # the MD5 entry ends the table

chunks = [
    (0x0, esp_image(0x200)),        # second-stage bootloader
    (0x8000, table),                # partition table
    (0x9000, rand(64)),             # NVS content: a routine write must not touch it
    (0x10000, esp_image(0x1800)),   # the app in ota_0
]
image = bytearray(b"\xff" * SIZE)
for off, data in chunks:
    image[off:off + len(data)] = data
image = bytes(image)


def plan(mode):
    return [{"address": a, "length": len(d), "sha256": hashlib.sha256(d).hexdigest()}
            for a, d in esp32_flash.write_plan(image, mode)]


(out / "esp32_vectors.json").write_text(json.dumps({
    "size": SIZE,
    "chunks": [{"offset": off, "hex": data.hex()} for off, data in chunks],
    "sha256": hashlib.sha256(image).hexdigest(),
    "plans": {"app": plan("app"), "full": plan("full")},
}, indent=2) + "\n")
print("ok", plan("app"), plan("full"))
