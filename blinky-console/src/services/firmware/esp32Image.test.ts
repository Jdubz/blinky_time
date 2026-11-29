import { describe, expect, it } from 'vitest';
import vectors from './__fixtures__/esp32_vectors.json';
import {
  checkEsp32Image,
  macFromSn,
  partitions,
  planEnd,
  snFromMac,
  writePlan,
} from './esp32Image';
import { md5Hex } from './md5';
import { sha256Hex } from './releases';

/** The synthetic merged image make_esp32_fixtures.py built (chunks over 0xFF fill). */
function image(): Uint8Array<ArrayBuffer> {
  const img = new Uint8Array(vectors.size).fill(0xff);
  for (const c of vectors.chunks) {
    img.set(
      Uint8Array.from(c.hex.match(/../g)!, h => parseInt(h, 16)),
      c.offset
    );
  }
  return img;
}

async function summary(plan: ReturnType<typeof writePlan>) {
  return Promise.all(
    plan.map(async r => ({
      address: r.address,
      length: r.data.length,
      sha256: await sha256Hex(new Uint8Array(r.data)),
    }))
  );
}

describe('the merged image fixture', () => {
  it('is the image the server-side vectors were made from', async () => {
    expect(await sha256Hex(image())).toBe(vectors.sha256);
  });
});

describe('writePlan matches blinky-server hosttools/esp32_flash.py write_plan', () => {
  it('routine (app): everything but NVS, trailing 0xFF dropped', async () => {
    expect(await summary(writePlan(image(), 'app'))).toEqual(vectors.plans.app);
  });

  it('recovery (full): the whole image from 0x0', async () => {
    expect(await summary(writePlan(image(), 'full'))).toEqual(vectors.plans.full);
  });

  it('never writes the NVS partition on a routine write', () => {
    const nvs = partitions(image()).find(p => p.label === 'nvs')!;
    for (const r of writePlan(image(), 'app')) {
      const end = r.address + r.data.length;
      expect(end <= nvs.offset || r.address >= nvs.offset + nvs.size).toBe(true);
    }
    expect(planEnd(writePlan(image(), 'app'))).toBe(0x12000);
  });
});

describe('checkEsp32Image refuses what the server refuses', () => {
  it('reads the partition table', () => {
    expect(checkEsp32Image(image()).map(p => p.label)).toEqual([
      'nvs',
      'otadata',
      'app0',
      'app1',
      'spiffs',
    ]);
  });

  it('no ESP image at 0x0', () => {
    const img = image();
    img[0] = 0;
    expect(() => checkEsp32Image(img)).toThrow(/no 0xE9 magic/);
  });

  it('an image for another chip', () => {
    const img = image();
    img[12] = 5; // ESP32-C3
    expect(() => checkEsp32Image(img)).toThrow(/chip id 5, not the ESP32-S3/);
  });

  it('an app-only image (no partition table)', () => {
    const img = image();
    img.fill(0xff, 0x8000, 0x9000);
    expect(() => checkEsp32Image(img)).toThrow(/app-only image/);
  });

  it('no ESP32-S3 app in the app partition', () => {
    const img = image();
    img[0x10000] = 0xff;
    expect(() => checkEsp32Image(img)).toThrow(/no ESP32-S3 app image at its app partition app0/);
  });

  it('a partition that is not sector aligned', () => {
    const img = image();
    img[0x8000 + 4 * 32 + 4] = 0x01; // spiffs offset 0x30001
    expect(() => checkEsp32Image(img)).toThrow(/spiffs is not sector aligned/);
  });

  it('a routine write with no NVS partition to keep', () => {
    const img = image();
    img.copyWithin(0x8000, 0x8000 + 32, 0x8000 + 0xc00); // drop the nvs entry
    expect(() => writePlan(img, 'app')).toThrow(/no NVS partition/);
    expect(writePlan(img, 'full')).toHaveLength(1);
  });
});

describe('the ESP32-S3 MAC and its json info sn', () => {
  // ESP.getEfuseMac() holds the MAC bytes little-endian; the firmware prints it high word first.
  it('converts both ways', () => {
    expect(macFromSn('00000100105E0002')).toBe('02:00:5E:10:00:01');
    expect(snFromMac('02:00:5e:10:00:01')).toBe('00000100105E0002');
  });

  it("refuses an sn that isn't an ESP32-S3 MAC (an nRF52840's FICR id)", () => {
    expect(() => macFromSn('D63BD31605B36A15')).toThrow(/not an ESP32-S3 MAC/);
  });
});

describe('md5Hex (RFC 1321 test suite)', () => {
  const enc = (s: string) => new TextEncoder().encode(s);
  it.each([
    ['', 'd41d8cd98f00b204e9800998ecf8427e'],
    ['a', '0cc175b9c0f1b6a831c399e269772661'],
    ['abc', '900150983cd24fb0d6963f7d28e17f72'],
    ['message digest', 'f96b697d7cb7938d525a2f31aaf161d0'],
    ['abcdefghijklmnopqrstuvwxyz', 'c3fcd3d76192e4007dfb496cca67e13b'],
    [
      'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789',
      'd174ab98d277d9f5a5611c2c9f419d9f',
    ],
    [
      '12345678901234567890123456789012345678901234567890123456789012345678901234567890',
      '57edf4a22be3c955ac49da2e2107b67a',
    ],
  ])('md5(%j)', (input, digest) => {
    expect(md5Hex(enc(input))).toBe(digest);
  });
});
