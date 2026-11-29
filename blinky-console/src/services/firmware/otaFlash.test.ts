import { describe, expect, it } from 'vitest';
import { parseFlashInfo } from './deviceGates';
import { FirmwareError, FirmwareNotice } from './errors';
import { BLE_S3_NOTICE, otaPlatformGate } from './otaFlash';

const info = (platform: string) =>
  parseFlashInfo({
    version: 'b240-aaaaaaaa',
    platform,
    sn: '00000100105E0002',
    ble: 'C2:11:22:33:44:55',
    millis: 100_000,
    device: { configured: true },
  });

describe('otaPlatformGate: signed OTA stays nRF52840-only', () => {
  it('lets an nRF52840 through on either connection', () => {
    expect(() => otaPlatformGate(info('nrf52840'), 'usb')).not.toThrow();
    expect(() => otaPlatformGate(info('nrf52840'), 'ble')).not.toThrow();
  });

  it('tells an ESP32-S3 over Bluetooth it is not available yet, as a notice, not an error', () => {
    let err: unknown;
    try {
      otaPlatformGate(info('esp32s3'), 'ble');
    } catch (e) {
      err = e;
    }
    expect(err).toBeInstanceOf(FirmwareNotice);
    expect((err as Error).message).toBe("Bluetooth update isn't available for this chip yet");
    expect(BLE_S3_NOTICE).toBe((err as Error).message);
  });

  it('refuses other platforms', () => {
    expect(() => otaPlatformGate(info('rp2040'), 'ble')).toThrow(FirmwareError);
    expect(() => otaPlatformGate(info('rp2040'), 'ble')).not.toThrow(FirmwareNotice);
  });
});
