import { describe, expect, it, vi } from 'vitest';
import type { Transport, TransportEvent, TransportEventCallback } from '../transport';
import type { WebSerialTransport } from '../transport/WebSerialTransport';
import vectors from './__fixtures__/esp32_vectors.json';
import { DeviceLink } from './deviceLink';
import { writePlan, type Region } from './esp32Image';
import {
  recoverEsp32OverUsb,
  updateEsp32OverUsb,
  type Esp32Deps,
  type Esp32Session,
} from './esp32Usb';
import type { FlashUi } from './flashFlow';
import type { Esp32Release, ReleaseEntry, ReleaseIndex } from './releases';
import { ESP32S3_USB_JTAG } from './usbIds';

const MAC = '02:00:5E:10:00:01';
const SN = '00000100105E0002'; // the same chip's `json info` sn

/** An ESP32-S3 app on the console protocol. Its uptime is past markStable unless set. */
class FakeS3 implements Transport {
  version = 'b240-aaaaaaaa';
  configured = true;
  millis = 100_000;
  sn = SN;
  sent: string[] = [];
  closed = 0;
  private listeners: TransportEventCallback[] = [];
  isSupported() {
    return true;
  }
  isConnected() {
    return true;
  }
  async connect() {}
  async disconnect() {
    this.closed++;
  }
  addEventListener(cb: TransportEventCallback) {
    this.listeners.push(cb);
  }
  removeEventListener(cb: TransportEventCallback) {
    this.listeners = this.listeners.filter(l => l !== cb);
  }
  private reply(line: string) {
    queueMicrotask(() => this.listeners.forEach(l => l({ type: 'line', line } as TransportEvent)));
  }
  async send(cmd: string) {
    this.sent.push(cmd);
    if (cmd === 'json info') {
      this.reply(
        JSON.stringify({
          version: this.version,
          platform: 'esp32s3',
          sn: this.sn,
          ble: '02:00:5E:10:00:03',
          millis: this.millis,
          device: this.configured
            ? { id: 'testbox_esp32', name: 'Grid', configured: true }
            : { configured: false, safeMode: true },
          fps: 100,
          audioOverruns: 0,
          audioSamplesLost: 0,
        })
      );
    } else if (cmd === 'restore_runtime_settings' || cmd === 'save') {
      this.reply('OK');
    }
  }
}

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

function entry(withS3 = true): ReleaseEntry {
  const f = (name: string) => ({ path: `b241/${name}`, sha256: '0'.repeat(64) });
  return {
    tag: 'b241',
    build: 241,
    version: 'b241-bbbbbbbb',
    git_sha: 'b'.repeat(40),
    settings_version: 70,
    device_version: 1,
    published_at: '2026-11-20T00:00:00Z',
    url: 'https://github.com/x/y/releases/tag/b241',
    files: {
      hex: f('a.hex'),
      uf2: f('a.uf2'),
      ...(withS3 ? { esp32s3: f('blinky-things-b241-esp32s3.bin') } : {}),
    },
  };
}

const b240 = { ...entry(), tag: 'b240', build: 240, version: 'b240-aaaaaaaa' };
const index: ReleaseIndex = { schema: 1, latest: 'b241', releases: [entry(), b240] };
const release: Esp32Release = { entry: entry(), image: image() };

interface Rig {
  dev: FakeS3;
  events: string[];
  writes: { regions: Region[]; eraseAll: boolean }[];
  deps: Esp32Deps;
  ui: FlashUi & { logs: string[]; confirm: ReturnType<typeof vi.fn> };
}

function rig(
  opts: {
    chip?: string;
    mac?: string;
    flashSize?: number;
    failWrite?: boolean;
    confirm?: boolean;
  } = {}
): Rig {
  const dev = new FakeS3();
  const events: string[] = [];
  const writes: Rig['writes'] = [];
  const session: Esp32Session = {
    chip: opts.chip ?? 'ESP32-S3',
    mac: opts.mac ?? MAC,
    flashSize: opts.flashSize ?? 8 * 1048576,
    write: async (regions, { eraseAll, onProgress }) => {
      events.push('write');
      if (opts.failWrite) throw new Error('Timeout');
      writes.push({ regions, eraseAll });
      onProgress(1);
      // The chip now holds the release; NVS goes only with a full erase.
      dev.version = 'b241-bbbbbbbb';
      if (eraseAll) dev.configured = false;
    },
    resetAndClose: async () => {
      events.push('reset');
    },
  };
  const deps: Esp32Deps = {
    open: vi.fn(async () => {
      events.push(`open(closed=${dev.closed})`);
      return session;
    }),
    reconnect: vi.fn(async (sn, _ui, app) => {
      events.push(`reconnect(${sn},${app?.usbVendorId?.toString(16)})`);
      return { transport: dev as unknown as WebSerialTransport, link: new DeviceLink(dev) };
    }),
  };
  const logs: string[] = [];
  const ui = {
    logs,
    log: (m: string) => logs.push(m),
    progress: () => {},
    ask: () => Promise.reject(new Error('unexpected ask')),
    confirm: vi.fn(async () => opts.confirm ?? true),
    committed: () => events.push('committed'),
    signal: new AbortController().signal,
  };
  return { dev, events, writes, deps, ui };
}

const port = {} as SerialPort;
const usbOf = (dev: FakeS3) => ({
  transport: dev as unknown as WebSerialTransport,
  link: new DeviceLink(dev),
  port,
});

describe('updateEsp32OverUsb (routine)', () => {
  it('writes everything but NVS, on the same chip, and checks the device that comes back', async () => {
    const r = rig();
    const info = await updateEsp32OverUsb(usbOf(r.dev), release, index, r.ui, r.deps);
    expect(info.version).toBe('b241-bbbbbbbb');
    // The app's port is closed before esptool opens it.
    expect(r.events).toEqual([
      'open(closed=1)',
      'committed',
      'write',
      'reset',
      `reconnect(${SN},303a)`,
    ]);
    expect(r.writes).toHaveLength(1);
    expect(r.writes[0].eraseAll).toBe(false);
    expect(r.writes[0].regions).toEqual(writePlan(image(), 'app'));
    expect(r.dev.sent.filter(c => c !== 'json info')).toEqual(['restore_runtime_settings', 'save']);
    expect(vi.mocked(r.deps.reconnect).mock.calls[0][2]).toEqual(ESP32S3_USB_JTAG);
  });

  it('refuses a different chip in the bootloader, writes nothing and resets it', async () => {
    const r = rig({ mac: '02:00:5E:10:00:99' });
    await expect(updateEsp32OverUsb(usbOf(r.dev), release, index, r.ui, r.deps)).rejects.toThrow(
      /different chip.*expected 02:00:5E:10:00:01/
    );
    expect(r.events).toEqual(['open(closed=1)', 'reset']);
  });

  it('refuses a chip that is not an ESP32-S3', async () => {
    const r = rig({ chip: 'ESP32-C3' });
    await expect(updateEsp32OverUsb(usbOf(r.dev), release, index, r.ui, r.deps)).rejects.toThrow(
      /ESP32-C3, not an ESP32-S3/
    );
    expect(r.writes).toHaveLength(0);
  });

  it('refuses when the image does not fit the flash', async () => {
    const r = rig({ flashSize: 0x10000 });
    await expect(updateEsp32OverUsb(usbOf(r.dev), release, index, r.ui, r.deps)).rejects.toThrow(
      /needs .* of flash/
    );
    expect(r.writes).toHaveLength(0);
  });

  it('says how to recover after a failed write, and still resets the chip', async () => {
    const r = rig({ failWrite: true });
    await expect(updateEsp32OverUsb(usbOf(r.dev), release, index, r.ui, r.deps)).rejects.toThrow(
      /failed partway.*Device won't start/
    );
    expect(r.events.slice(-2)).toEqual(['write', 'reset']);
    expect(r.deps.reconnect).not.toHaveBeenCalled();
  });

  it('applies the preflight gates before esptool touches the chip', async () => {
    const r = rig();
    r.dev.configured = false;
    await expect(updateEsp32OverUsb(usbOf(r.dev), release, index, r.ui, r.deps)).rejects.toThrow(
      /unconfigured/
    );
    expect(r.deps.open).not.toHaveBeenCalled();
    expect(r.dev.closed).toBe(1);
  });

  it('fails the update when the device comes back on the wrong version', async () => {
    const r = rig();
    r.deps.reconnect = vi.fn(async () => {
      r.dev.version = 'b240-aaaaaaaa';
      return { transport: r.dev as unknown as WebSerialTransport, link: new DeviceLink(r.dev) };
    });
    await expect(updateEsp32OverUsb(usbOf(r.dev), release, index, r.ui, r.deps)).rejects.toThrow(
      /expected b241-bbbbbbbb/
    );
    expect(r.dev.sent).not.toContain('save');
  });
});

describe('recoverEsp32OverUsb', () => {
  const load = vi.fn(async () => release);

  it('erases the whole chip after the operator accepts, then checks it unconfigured', async () => {
    const r = rig();
    const info = await recoverEsp32OverUsb(port, entry(), load, r.ui, r.deps);
    expect(info.version).toBe('b241-bbbbbbbb');
    expect(r.ui.confirm.mock.calls[0][0][0].kind).toBe('erase');
    expect(r.writes[0].eraseAll).toBe(true);
    expect(r.writes[0].regions).toEqual(writePlan(image(), 'full'));
    // The expected chip comes from esptool's MAC: no "before" to compare.
    expect(r.events[r.events.length - 1]).toBe(`reconnect(${SN},303a)`);
    expect(r.ui.logs.some(l => /no device configuration/.test(l))).toBe(true);
    expect(r.dev.sent).not.toContain('save');
  });

  it('stops without writing when the operator declines the erase', async () => {
    const r = rig({ confirm: false });
    await expect(recoverEsp32OverUsb(port, entry(), load, r.ui, r.deps)).rejects.toThrow(
      'Cancelled'
    );
    expect(r.writes).toHaveLength(0);
    expect(r.events).toEqual(['open(closed=0)', 'reset']);
  });

  it('is not available for a release without an ESP32-S3 image, before touching the chip', async () => {
    const r = rig();
    await expect(recoverEsp32OverUsb(port, entry(false), load, r.ui, r.deps)).rejects.toThrow(
      /no ESP32-S3 image, so it isn't available for this chip/
    );
    expect(r.deps.open).not.toHaveBeenCalled();
  });
});
