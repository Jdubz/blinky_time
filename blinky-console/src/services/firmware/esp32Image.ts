import { FirmwareError } from './errors';

/**
 * The ESP32-S3 merged flash image (`blinky-things-b<N>-esp32s3.bin`, written
 * at 0x0) and what gets written of it. A line-for-line port of blinky-server's
 * hosttools/esp32_flash.py (check_image, write_plan), so a browser write is
 * the server's write: keep the two in sync.
 *
 *   app   a routine update: everything but the NVS partition, so the device
 *         config and saved settings survive (the server's default mode).
 *         Bootloader, partition table, otadata and the app are all written,
 *         so the chip boots the new app whichever OTA slot it ran before.
 *   full  recovery: the whole chip erased first, then the image (the
 *         server's auto-recovery mode). NVS is cleared too.
 *
 * Trailing 0xFF is not written (the image is padded to the flash size).
 */

const ESP_IMAGE_MAGIC = 0xe9;
/** esp_image_header_t.chip_id (ESP-IDF esp_app_format.h): ESP_CHIP_ID_ESP32S3 */
export const ESP32S3_CHIP_ID = 9;
const PARTITION_TABLE_OFFSET = 0x8000;
const PARTITION_TABLE_SIZE = 0xc00;
const PARTITION_ENTRY_SIZE = 32; // <2sBBII16sI: magic, type, subtype, offset, size, label, flags
const TYPE_APP = 0x00;
const TYPE_DATA = 0x01;
const SUBTYPE_FACTORY = 0x00;
const SUBTYPE_OTA_0 = 0x10;
const SUBTYPE_NVS = 0x02;
const SECTOR = 0x1000;

export type Esp32WriteMode = 'app' | 'full';

export interface Partition {
  type: number;
  subtype: number;
  offset: number;
  size: number;
  label: string;
}

export interface Region {
  address: number;
  data: Uint8Array;
}

function u16(b: Uint8Array, at: number): number {
  return b[at] | (b[at + 1] << 8);
}

function u32(b: Uint8Array, at: number): number {
  return (b[at] | (b[at + 1] << 8) | (b[at + 2] << 16) | (b[at + 3] << 24)) >>> 0;
}

/** The chip id of the ESP image at `offset`, or null if there is no ESP image there. */
export function espChipId(data: Uint8Array, offset = 0): number | null {
  if (data.length < offset + 24 || data[offset] !== ESP_IMAGE_MAGIC) return null;
  return u16(data, offset + 12);
}

/** The partition table at 0x8000 (ESP-IDF gen_esp32part.py's binary format). */
export function partitions(image: Uint8Array): Partition[] {
  const out: Partition[] = [];
  for (let i = 0; i < PARTITION_TABLE_SIZE; i += PARTITION_ENTRY_SIZE) {
    const at = PARTITION_TABLE_OFFSET + i;
    if (at + PARTITION_ENTRY_SIZE > image.length) break;
    if (image[at] !== 0xaa || image[at + 1] !== 0x50) break; // the MD5 entry (0xEBEB) or the 0xFF end
    const labelBytes = image.subarray(at + 12, at + 28);
    const nul = labelBytes.indexOf(0);
    out.push({
      type: image[at + 2],
      subtype: image[at + 3],
      offset: u32(image, at + 4),
      size: u32(image, at + 8),
      label: String.fromCharCode(...(nul < 0 ? labelBytes : labelBytes.subarray(0, nul))),
    });
  }
  return out;
}

const hex = (n: number) => '0x' + n.toString(16);

/** Refuse anything but a merged ESP32-S3 full-flash image; return its partition table. */
export function checkEsp32Image(image: Uint8Array): Partition[] {
  const chip = espChipId(image);
  if (chip === null) {
    throw new FirmwareError('not an ESP image at 0x0 (no 0xE9 magic): not a merged ESP32 image');
  }
  if (chip !== ESP32S3_CHIP_ID) {
    throw new FirmwareError(
      `the image at 0x0 is for chip id ${chip}, not the ESP32-S3 (${ESP32S3_CHIP_ID})`
    );
  }
  const parts = partitions(image);
  if (!parts.length) {
    throw new FirmwareError('no partition table at 0x8000: an app-only image, not a merged one');
  }
  const apps = parts.filter(
    p => p.type === TYPE_APP && (p.subtype === SUBTYPE_FACTORY || p.subtype === SUBTYPE_OTA_0)
  );
  if (!apps.length) {
    throw new FirmwareError('the partition table has no factory or ota_0 app partition');
  }
  const app = apps.reduce((a, b) => (b.offset < a.offset ? b : a));
  if (espChipId(image, app.offset) !== ESP32S3_CHIP_ID) {
    throw new FirmwareError(
      `no ESP32-S3 app image at its app partition ${app.label} (${hex(app.offset)})`
    );
  }
  for (const p of parts) {
    if (p.offset % SECTOR || p.size % SECTOR) {
      throw new FirmwareError(`partition ${p.label} is not sector aligned`);
    }
  }
  return parts;
}

/** Where the image's content ends: trailing 0xFF dropped, rounded up to a sector. */
function trimmedEnd(image: Uint8Array): number {
  let end = image.length;
  while (end > 0 && image[end - 1] === 0xff) end--;
  return Math.min(image.length, Math.ceil(end / SECTOR) * SECTOR);
}

/**
 * The regions to write. `app`: all but the NVS partition; `full`: the whole
 * image (after a full chip erase).
 */
export function writePlan(image: Uint8Array, mode: Esp32WriteMode): Region[] {
  const parts = checkEsp32Image(image);
  const end = trimmedEnd(image);
  if (mode === 'full') return [{ address: 0, data: image.subarray(0, end) }];
  const nvs = parts.filter(p => p.type === TYPE_DATA && p.subtype === SUBTYPE_NVS);
  if (!nvs.length) {
    throw new FirmwareError(
      'the partition table has no NVS partition, so a routine write has nothing to keep'
    );
  }
  const regions: Region[] = [];
  let start = 0;
  for (const p of [...nvs].sort((a, b) => a.offset - b.offset)) {
    if (p.offset > start) {
      regions.push({ address: start, data: image.subarray(start, Math.min(p.offset, end)) });
    }
    start = p.offset + p.size;
  }
  if (start < end) regions.push({ address: start, data: image.subarray(start, end) });
  return regions.filter(r => r.data.length > 0);
}

export function planEnd(plan: Region[]): number {
  return Math.max(...plan.map(r => r.address + r.data.length));
}

/**
 * The chip's MAC from its `json info` "sn". The ESP32-S3 firmware prints
 * ESP.getEfuseMac() as two 32-bit words, high first (hal/esp32s3/InfoHal.h);
 * that integer holds the six MAC bytes little-endian, so the sn is "0000"
 * and the MAC's bytes in reverse order. esptool reads the same MAC from
 * eFuse in download mode, which ties the chip on the port to the device
 * that answered `json info` (the server checks the MAC the same way).
 */
export function macFromSn(sn: string): string {
  const m = /^0000([0-9A-F]{12})$/i.exec(sn);
  if (!m) {
    throw new FirmwareError(
      `the device's serial number ${sn} is not an ESP32-S3 MAC, so the chip can't be identified`
    );
  }
  const bytes = m[1].toUpperCase().match(/../g)!;
  return bytes.reverse().join(':');
}

/** Inverse of {@link macFromSn}: the `json info` "sn" an ESP32-S3 with this MAC reports. */
export function snFromMac(mac: string): string {
  const bytes = mac.toUpperCase().split(':');
  if (bytes.length !== 6 || bytes.some(b => !/^[0-9A-F]{2}$/.test(b))) {
    throw new FirmwareError(`${mac} is not a MAC`);
  }
  return '0000' + bytes.reverse().join('');
}
