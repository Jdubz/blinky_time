import { afterEach, describe, expect, it, vi } from 'vitest';
import type { WebSerialTransport } from '../transport/WebSerialTransport';
import { parseFlashInfo } from './deviceGates';
import type { DeviceLink } from './deviceLink';
import type { FlashUi } from './flashFlow';
import type { Esp32Release, OtaRelease, ReleaseEntry, ReleaseIndex } from './releases';
import { ESP32S3_USB_JTAG, NRF52840_APP } from './usbIds';
import {
  connectUsbDevice,
  updateIdentified,
  type UsbDevice,
  type UsbUpdateDeps,
} from './usbUpdate';

function entry(files: { ota?: boolean; s3?: boolean } = { ota: true, s3: true }): ReleaseEntry {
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
      ...(files.ota ? { bin: f('a.bin'), otam: f('a.otam') } : {}),
      ...(files.s3 ? { esp32s3: f('a-esp32s3.bin') } : {}),
    },
  };
}

const index = { schema: 1, latest: 'b241', releases: [entry()] } as ReleaseIndex;

function device(platform: string): UsbDevice & { disconnect: ReturnType<typeof vi.fn> } {
  const disconnect = vi.fn(async () => {});
  return {
    disconnect,
    transport: { disconnect } as unknown as WebSerialTransport,
    link: {} as DeviceLink,
    port: {} as SerialPort,
    info: parseFlashInfo({
      version: 'b240-aaaaaaaa',
      platform,
      sn: platform === 'esp32s3' ? '00000100105E0002' : 'D63BD31605B36A15',
      ble: 'C2:11:22:33:44:55',
      millis: 100_000,
      device: { id: 'x', configured: true },
    }),
  };
}

function ui(): FlashUi & { logs: string[] } {
  const logs: string[] = [];
  return {
    logs,
    log: m => logs.push(m),
    progress: () => {},
    ask: () => Promise.reject(new Error('unexpected ask')),
    confirm: async () => true,
    committed: () => {},
    signal: new AbortController().signal,
  };
}

const done = { version: 'b241-bbbbbbbb' } as never;

function deps(over: Partial<UsbUpdateDeps> = {}): UsbUpdateDeps {
  return {
    loadOta: vi.fn(async e => ({ entry: e, image: new Uint8Array(8) }) as unknown as OtaRelease),
    loadEsp32: vi.fn(async e => ({ entry: e, image: new Uint8Array(8) }) as Esp32Release),
    // The real updateDevice runs the loader once the chip answered; so does this one.
    nrf: vi.fn(async (_m, load) => {
      await load();
      return done;
    }),
    esp32: vi.fn(async () => done),
    ...over,
  };
}

describe('updateIdentified routes by json info platform', () => {
  it('nrf52840 → signed OTA over the open port, with the OTA pair', async () => {
    const d = deps();
    const dev = device('nrf52840');
    await updateIdentified(dev, entry(), index, ui(), d);
    expect(vi.mocked(d.nrf).mock.calls[0][0]).toBe('usb');
    expect(vi.mocked(d.nrf).mock.calls[0][4]).toBe(dev.transport);
    expect(d.loadOta).toHaveBeenCalled();
    expect(d.loadEsp32).not.toHaveBeenCalled();
    expect(d.esp32).not.toHaveBeenCalled();
  });

  it('esp32s3 → esptool, with the ESP32-S3 image', async () => {
    const d = deps();
    const dev = device('esp32s3');
    await updateIdentified(dev, entry(), index, ui(), d);
    expect(d.loadEsp32).toHaveBeenCalled();
    expect(vi.mocked(d.esp32).mock.calls[0][0]).toBe(dev);
    expect(d.nrf).not.toHaveBeenCalled();
    expect(d.loadOta).not.toHaveBeenCalled();
  });

  it('a release without the ESP32-S3 image is not available for an ESP32-S3', async () => {
    const d = deps();
    const dev = device('esp32s3');
    await expect(updateIdentified(dev, entry({ ota: true }), index, ui(), d)).rejects.toThrow(
      /no ESP32-S3 image, so it isn't available for this chip/
    );
    expect(d.loadEsp32).not.toHaveBeenCalled();
    expect(d.esp32).not.toHaveBeenCalled();
    expect(dev.disconnect).toHaveBeenCalled();
  });

  it('a release without the signed OTA pair is not available for an nRF52840', async () => {
    const d = deps();
    await expect(
      updateIdentified(device('nrf52840'), entry({ s3: true }), index, ui(), d)
    ).rejects.toThrow(/no signed nRF52840 update, so it isn't available for this chip/);
    expect(d.loadOta).not.toHaveBeenCalled();
  });

  it('never reaches an ESP32-S3 when its image fails verification', async () => {
    const d = deps({
      loadEsp32: vi.fn(async () => {
        throw new Error('sha256 mismatch');
      }),
    });
    const dev = device('esp32s3');
    await expect(updateIdentified(dev, entry(), index, ui(), d)).rejects.toThrow(
      /did not pass their checks, so nothing was sent.*sha256 mismatch/
    );
    expect(d.esp32).not.toHaveBeenCalled();
    expect(dev.disconnect).toHaveBeenCalled();
  });

  it('refuses an unknown platform', async () => {
    const d = deps();
    const dev = device('rp2040');
    await expect(updateIdentified(dev, entry(), index, ui(), d)).rejects.toThrow(
      /platform is "rp2040": this page can't update it/
    );
    expect(d.nrf).not.toHaveBeenCalled();
    expect(d.esp32).not.toHaveBeenCalled();
    expect(dev.disconnect).toHaveBeenCalled();
  });
});

describe('connectUsbDevice', () => {
  afterEach(() => {
    vi.unstubAllGlobals();
    vi.useRealTimers();
  });

  function silentPort(info: SerialPortInfo) {
    return {
      open: vi.fn(async () => {}),
      close: vi.fn(async () => {}),
      setSignals: vi.fn(async () => {}),
      readable: {
        getReader: () => ({
          read: () => new Promise(() => {}),
          cancel: async () => {},
          releaseLock: () => {},
        }),
      },
      writable: { getWriter: () => ({ write: async () => {}, releaseLock: () => {} }) },
      getInfo: () => info,
    };
  }

  it('offers both chips in the picker and sends a silent ESP32-S3 to recovery', async () => {
    vi.useFakeTimers();
    const port = silentPort({ usbVendorId: 0x303a, usbProductId: 0x1001 });
    const requestPort = vi.fn(async () => port);
    vi.stubGlobal('navigator', { ...navigator, serial: { requestPort, getPorts: async () => [] } });
    const u = {
      ...ui(),
      ask: async <T>(_p: string, o: { action: () => Promise<T> }[]) => o[0].action(),
    };
    const p = connectUsbDevice(u);
    const failed = expect(p).rejects.toThrow(/No reply to `json info`.*Device won't start/);
    await vi.advanceTimersByTimeAsync(6000);
    await failed;
    expect(requestPort.mock.calls[0]).toEqual([{ filters: [NRF52840_APP, ESP32S3_USB_JTAG] }]);
    expect(port.close).toHaveBeenCalled();
  });
});
