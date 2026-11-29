import { describe, expect, it } from 'vitest';
import { parseFlashInfo } from './deviceGates';
import { FirmwareError } from './errors';
import { otaPlatformGate } from './otaFlash';

const info = (platform: string) =>
  parseFlashInfo({
    version: 'b240-aaaaaaaa',
    platform,
    sn: '00000100105E0002',
    ble: 'C2:11:22:33:44:55',
    millis: 100_000,
    device: { configured: true },
  });

describe("otaPlatformGate: which chip's signed pair is sent", () => {
  it('sends an nRF52840 its pair on either connection', () => {
    expect(otaPlatformGate(info('nrf52840'), 'usb')).toBe('nrf52840');
    expect(otaPlatformGate(info('nrf52840'), 'ble')).toBe('nrf52840');
  });

  it('sends an ESP32-S3 its own pair over Bluetooth (blinky-firmware docs/ESP32S3_OTA.md)', () => {
    expect(otaPlatformGate(info('esp32s3'), 'ble')).toBe('esp32s3');
  });

  it('leaves an ESP32-S3 on USB to esptool', () => {
    expect(() => otaPlatformGate(info('esp32s3'), 'usb')).toThrow(/esptool/);
  });

  it('refuses other platforms', () => {
    expect(() => otaPlatformGate(info('rp2040'), 'ble')).toThrow(FirmwareError);
  });
});
