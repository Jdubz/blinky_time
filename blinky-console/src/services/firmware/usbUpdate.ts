import { WebSerialTransport } from '../transport/WebSerialTransport';
import type { FlashInfo } from './deviceGates';
import { DeviceLink } from './deviceLink';
import { FirmwareError } from './errors';
import { updateEsp32OverUsb } from './esp32Usb';
import { openUnlessCancelled, type FlashUi } from './flashFlow';
import { updateDevice } from './otaFlash';
import {
  isOtaRelease,
  loadEsp32Release,
  loadOtaRelease,
  type Esp32Release,
  type OtaRelease,
  type ReleaseEntry,
  type ReleaseIndex,
} from './releases';
import { ESP32S3_USB_JTAG, matchesFilter, NRF52840_APP } from './usbIds';

/**
 * A USB update: the operator chooses the device (the picker offers both
 * chips), the page reads `json info`, and its "platform" picks the path.
 * The operator never says which chip it is.
 *
 *   nrf52840  signed OTA through the running app (otaFlash.ts), unchanged
 *   esp32s3   esptool over its USB Serial/JTAG (esp32Usb.ts)
 *   other     refused
 *
 * The release's files for that chip are downloaded and checked only then,
 * before anything is sent to the device. A release without them is "not
 * available for this chip".
 */

export interface UsbDevice {
  transport: WebSerialTransport;
  link: DeviceLink;
  port: SerialPort;
  info: FlashInfo;
}

/** Wrap a download/check failure: nothing was sent to the device. */
export function filesFailed(err: unknown): FirmwareError {
  return new FirmwareError(
    `The firmware files did not pass their checks, so nothing was sent to the device: ${
      err instanceof Error ? err.message : String(err)
    }`
  );
}

/** Pick, open and identify the device. Exported for tests. */
export async function connectUsbDevice(ui: FlashUi): Promise<UsbDevice> {
  const transport = new WebSerialTransport(115200, [NRF52840_APP, ESP32S3_USB_JTAG]);
  await ui.ask('Plug the device into this computer with a USB data cable, then choose it.', [
    {
      label: 'Choose USB device',
      action: () =>
        openUnlessCancelled(
          () => transport.connect(),
          () => transport.disconnect(),
          ui
        ),
    },
  ]);
  const port = transport.serialPort!;
  const link = new DeviceLink(transport);
  try {
    return { transport, link, port, info: await link.info() };
  } catch (err) {
    await transport.disconnect();
    const s3 = matchesFilter(port.getInfo(), ESP32S3_USB_JTAG);
    throw new FirmwareError(
      `${err instanceof Error ? err.message : String(err)}. ` +
        (s3
          ? "This ESP32-S3's firmware isn't answering. If it doesn't start, tick \"Device won't " +
            'start" and install again: that reaches it through its bootloader.'
          : 'If the device doesn\'t start, tick "Device won\'t start" and follow the steps.')
    );
  }
}

export interface UsbUpdateDeps {
  loadOta: (entry: ReleaseEntry) => Promise<OtaRelease>;
  loadEsp32: (entry: ReleaseEntry) => Promise<Esp32Release>;
  nrf: typeof updateDevice;
  esp32: typeof updateEsp32OverUsb;
}

const defaultDeps: UsbUpdateDeps = {
  loadOta: entry => loadOtaRelease(entry),
  loadEsp32: entry => loadEsp32Release(entry),
  nrf: updateDevice,
  esp32: updateEsp32OverUsb,
};

/** Route an identified device to its chip's update. Owns `dev`: it is closed however this ends. */
export async function updateIdentified(
  dev: UsbDevice,
  entry: ReleaseEntry,
  index: ReleaseIndex,
  ui: FlashUi,
  deps: UsbUpdateDeps = defaultDeps
): Promise<FlashInfo> {
  const { platform } = dev.info;
  ui.log(`Chip: ${platform}`);
  if (platform === 'nrf52840') {
    // updateDevice closes the transport however it ends.
    return deps.nrf(
      'usb',
      async () => {
        if (!isOtaRelease(entry)) {
          throw new FirmwareError(
            `${entry.tag} has no signed nRF52840 update, so it isn't available for this chip`
          );
        }
        ui.progress(`Downloading and checking ${entry.tag}`, null);
        const release = await deps.loadOta(entry).catch(err => {
          throw filesFailed(err);
        });
        ui.log(
          `${entry.version}: checksums and signed manifest verified (${release.image.length} bytes)`
        );
        return release;
      },
      index,
      ui,
      dev.transport
    );
  }
  if (platform === 'esp32s3') {
    let release: Esp32Release;
    try {
      if (!entry.files.esp32s3) {
        throw new FirmwareError(
          `${entry.tag} has no ESP32-S3 image, so it isn't available for this chip`
        );
      }
      ui.progress(`Downloading and checking the ESP32-S3 image of ${entry.tag}`, null);
      release = await deps.loadEsp32(entry).catch(err => {
        throw filesFailed(err);
      });
    } catch (err) {
      await dev.transport.disconnect();
      throw err;
    }
    ui.log(
      `${entry.version}: ESP32-S3 image checksum and layout verified (${release.image.length} bytes)`
    );
    return deps.esp32(dev, release, index, ui);
  }
  await dev.transport.disconnect();
  throw new FirmwareError(`This device's platform is "${platform}": this page can't update it`);
}

/** The whole USB update: choose the device, identify it, update it. */
export async function updateOverUsb(
  entry: ReleaseEntry,
  index: ReleaseIndex,
  ui: FlashUi
): Promise<FlashInfo> {
  return updateIdentified(await connectUsbDevice(ui), entry, index, ui);
}
