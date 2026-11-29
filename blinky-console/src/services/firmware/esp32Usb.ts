import { logger } from '../../lib/logger';
import type { WebSerialTransport } from '../transport/WebSerialTransport';
import type { FlashInfo } from './deviceGates';
import type { DeviceLink } from './deviceLink';
import { FirmwareError } from './errors';
import { macFromSn, planEnd, snFromMac, writePlan, type Region } from './esp32Image';
import { checkAborted, finishAfterFlash, preflight, type FlashUi } from './flashFlow';
import { md5Hex } from './md5';
import type { Esp32Release, ReleaseEntry, ReleaseIndex } from './releases';
import { reconnectApp } from './usbFlash';
import { ESP32S3_USB_JTAG, matchesFilter, NRF52840_ANY } from './usbIds';

/**
 * ESP32-S3 over its USB Serial/JTAG with Espressif's esptool-js, the
 * browser counterpart of blinky-server's esptool write
 * (blinky_server/firmware/esp32_flash.py, hosttools/esp32_flash.py):
 *
 *   routine   the app answers `json info`: the same preflight gates as the
 *             nRF52840 (configured, confirmations, uptime), then everything
 *             but NVS (settings and device config survive), then the same
 *             post-flash checks.
 *   recovery  no app answers: the chip is reached through its ROM bootloader
 *             (always reachable over USB Serial/JTAG, crashed or not),
 *             erased whole and written, as the server's auto-recovery does.
 *
 * Into and out of the ROM download mode with no BOOT button: esptool's
 * USB-JTAG-Serial reset sequence on the way in (esptool-js picks it for
 * 303a:1001, as esptool's `default-reset` does), and esptool's hard reset
 * (RTS pulse with DTR released) on the way out, so the chip boots the app.
 *
 * Identity: the chip in download mode must be an ESP32-S3 with the MAC the
 * app reported (its `json info` sn), as the server requires the MAC it
 * expects. Every written region is checked by MD5 on the chip.
 */

/** esptool's HardReset for a non-OTG port: RTS (EN low) for 100 ms, DTR (IO0) released. */
const HARD_RESET = 'D0|R1|W100|R0';
/** USB Serial/JTAG ignores the line rate; one rate also skips esptool-js's port reopen. */
const BAUD = 115200;

/** One esptool session on a chip held in its ROM download mode. */
export interface Esp32Session {
  /** esptool's chip name, "ESP32-S3" for ours. */
  readonly chip: string;
  /** "AA:BB:CC:DD:EE:FF" from eFuse. */
  readonly mac: string;
  /** Detected flash size in bytes, or null if the flash id didn't map to a size. */
  readonly flashSize: number | null;
  /** Write and MD5-verify each region (erasing the whole chip first if asked). */
  write(
    regions: Region[],
    opts: { eraseAll: boolean; onProgress: (fraction: number) => void }
  ): Promise<void>;
  /** Reset the chip into its app and release the port. Never throws. */
  resetAndClose(): Promise<void>;
}

export type OpenEsp32 = (port: SerialPort, ui: FlashUi) => Promise<Esp32Session>;

/** The real session: esptool-js, loaded only when an ESP32-S3 is flashed. */
export const openEsptool: OpenEsp32 = async (port, ui) => {
  const { ESPLoader, Transport } = await import('esptool-js');
  const transport = new Transport(port, false);
  const loader = new ESPLoader({
    transport,
    baudrate: BAUD,
    romBaudrate: BAUD,
    terminal: {
      clean: () => {},
      writeLine: line => logger.debug('[esptool] ' + line),
      write: text => logger.debug('[esptool] ' + text),
    },
  });
  const close = async () => {
    try {
      await transport.disconnect();
    } catch (err) {
      // The chip may already have re-enumerated after its reset.
      logger.warn('esptool port close failed', { error: err });
    }
  };
  ui.progress('Starting the ESP32-S3 bootloader', null);
  let flashSize: number | null;
  let mac: string;
  try {
    // Opens the port, resets into download mode (USB-JTAG-Serial sequence),
    // syncs, detects the chip, reads its MAC and starts the flasher stub.
    await loader.main('default_reset');
    mac = (await loader.chip.readMac(loader)).toUpperCase();
    const size = await loader.detectFlashSize();
    flashSize = size
      ? loader.flashSizeBytes(size as Parameters<typeof loader.flashSizeBytes>[0])
      : null;
  } catch (err) {
    await close();
    throw new FirmwareError(
      `Could not reach the ESP32-S3's bootloader over USB (${err instanceof Error ? err.message : String(err)}). ` +
        'Unplug the device, plug it back in and try again.'
    );
  }
  return {
    chip: loader.chip.CHIP_NAME,
    mac,
    flashSize,
    async write(regions, { eraseAll, onProgress }) {
      const total = regions.reduce((n, r) => n + r.data.length, 0);
      const before = regions.map((_, i) =>
        regions.slice(0, i).reduce((n, r) => n + r.data.length, 0)
      );
      await loader.writeFlash({
        fileArray: regions.map(r => ({ address: r.address, data: r.data })),
        flashMode: 'keep',
        flashFreq: 'keep',
        flashSize: 'keep', // as the server: the image header stays as built
        eraseAll,
        compress: true,
        // `written`/`of` count compressed bytes of region i.
        reportProgress: (i, written, of) =>
          onProgress((before[i] + (of ? (written / of) * regions[i].data.length : 0)) / total),
        calculateMD5Hash: md5Hex,
      });
    },
    async resetAndClose() {
      try {
        await loader.after('custom_reset', undefined, HARD_RESET);
      } catch (err) {
        logger.warn('esptool hard reset failed', { error: err });
      }
      await close();
    },
  };
};

const kb = (n: number) => `${Math.ceil(n / 1024)} KB`;

/** The chip in download mode must be the one expected, and the image must fit it. */
function checkChip(esp: Esp32Session, plan: Region[], expectMac: string | null): void {
  if (esp.chip !== 'ESP32-S3') {
    throw new FirmwareError(`The chip on that port is an ${esp.chip}, not an ESP32-S3`);
  }
  if (expectMac && esp.mac !== expectMac) {
    throw new FirmwareError(
      `A different chip is in the bootloader (MAC ${esp.mac}, expected ${expectMac}). Nothing was written.`
    );
  }
  if (esp.flashSize === null) throw new FirmwareError("Could not read the chip's flash size");
  const end = planEnd(plan);
  if (end > esp.flashSize) {
    throw new FirmwareError(
      `The image needs ${kb(end)} of flash; this chip has ${kb(esp.flashSize)}`
    );
  }
}

async function writeImage(
  esp: Esp32Session,
  plan: Region[],
  eraseAll: boolean,
  ui: FlashUi
): Promise<void> {
  const bytes = plan.reduce((n, r) => n + r.data.length, 0);
  ui.log(
    `Writing ${bytes} bytes: ` +
      plan.map(r => `0x${r.address.toString(16)}+${r.data.length}`).join(', ') +
      (eraseAll ? ' (whole chip erased first)' : ' (NVS kept)')
  );
  if (eraseAll) ui.progress('Erasing the chip (about 30 s)', null);
  try {
    await esp.write(plan, {
      eraseAll,
      onProgress: f => ui.progress(`Writing the firmware (${Math.round(f * 100)}%)`, f),
    });
  } catch (err) {
    throw new FirmwareError(
      `The write failed partway (${err instanceof Error ? err.message : String(err)}). The device ` +
        'may not start until it is recovered: tick "Device won\'t start" on this page and install again.'
    );
  }
  ui.log('Written and verified on the chip (MD5 of every region)');
}

export interface Esp32Deps {
  open: OpenEsp32;
  reconnect: typeof reconnectApp;
}

const defaultDeps: Esp32Deps = { open: openEsptool, reconnect: reconnectApp };

/**
 * Routine update of an ESP32-S3 whose app answered `json info` on `usb`
 * (still open). Closes it before esptool takes the port.
 */
export async function updateEsp32OverUsb(
  usb: { transport: WebSerialTransport; link: DeviceLink; port: SerialPort },
  release: Esp32Release,
  index: ReleaseIndex,
  ui: FlashUi,
  deps: Esp32Deps = defaultDeps
): Promise<FlashInfo> {
  let before: FlashInfo;
  let plan: Region[];
  let expectMac: string;
  try {
    plan = writePlan(release.image, 'app');
    before = await preflight(usb.link, release, index, ui);
    expectMac = macFromSn(before.sn);
    checkAborted(ui);
  } finally {
    // esptool opens the port itself.
    await usb.transport.disconnect();
  }

  const esp = await deps.open(usb.port, ui);
  try {
    checkChip(esp, plan, expectMac);
    ui.log(`ESP32-S3 ${esp.mac} is in its bootloader`);
    checkAborted(ui);
    ui.committed();
    await writeImage(esp, plan, false, ui);
  } finally {
    // Out of download mode whatever happened: back to the old app if nothing
    // was written, into the new one if it was.
    ui.progress('Restarting the device', null);
    await esp.resetAndClose();
  }
  const back = await deps.reconnect(before.sn, ui, ESP32S3_USB_JTAG);
  return finishAfterFlash(back.link, before, release.entry.version, ui, () =>
    back.transport.disconnect()
  );
}

/** The recovery prompt's port option: an ESP32-S3 by its USB Serial/JTAG. */
export async function pickEsp32Port(): Promise<SerialPort> {
  let port: SerialPort;
  try {
    port = await navigator.serial.requestPort({ filters: [ESP32S3_USB_JTAG, NRF52840_ANY] });
  } catch (err) {
    if (err instanceof DOMException && err.name === 'NotFoundError')
      throw new FirmwareError('No USB device chosen');
    throw new FirmwareError(`The browser would not open the port picker: ${String(err)}`);
  }
  if (!matchesFilter(port.getInfo(), ESP32S3_USB_JTAG)) {
    throw new FirmwareError(
      'That is an nRF52840 device. Double-press its reset button so its XIAO-SENSE drive ' +
        'appears, then choose the drive.'
    );
  }
  return port;
}

/**
 * Recovery of an ESP32-S3 that doesn't answer: found through its ROM
 * bootloader (esptool's chip detection), erased whole and written, as the
 * server's auto-recovery does. The device config goes with NVS, which the
 * operator accepts first.
 */
export async function recoverEsp32OverUsb(
  port: SerialPort,
  entry: ReleaseEntry,
  load: (entry: ReleaseEntry) => Promise<Esp32Release>,
  ui: FlashUi,
  deps: Esp32Deps = defaultDeps
): Promise<FlashInfo> {
  if (!entry.files.esp32s3) {
    throw new FirmwareError(
      `${entry.tag} has no ESP32-S3 image, so it isn't available for this chip. Choose a release that has one.`
    );
  }
  const release = await load(entry);
  const plan = writePlan(release.image, 'full');
  ui.log(`${entry.version}: ESP32-S3 image checksum and layout verified`);
  checkAborted(ui);

  const esp = await deps.open(port, ui);
  let mac: string;
  try {
    checkChip(esp, plan, null);
    mac = esp.mac;
    ui.log(`Found an ESP32-S3 (${mac}) in its bootloader`);
    const ok = await ui.confirm([
      {
        kind: 'erase',
        message:
          'Recovery erases the whole chip, as the server does, including its device configuration ' +
          '(LED layout) and saved settings. It starts unconfigured afterwards and needs its ' +
          'configuration restored.',
      },
    ]);
    if (!ok) throw new FirmwareError('Cancelled');
    checkAborted(ui);
    ui.committed();
    await writeImage(esp, plan, true, ui);
  } finally {
    ui.progress('Restarting the device', null);
    await esp.resetAndClose();
  }
  const back = await deps.reconnect(snFromMac(mac), ui, ESP32S3_USB_JTAG);
  return finishAfterFlash(back.link, null, entry.version, ui, () => back.transport.disconnect(), {
    erased: true,
  });
}
