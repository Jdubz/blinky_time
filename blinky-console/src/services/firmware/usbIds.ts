/**
 * USB identities of the chips the updater talks to. The port picker offers
 * only these, and the chip that answers is then told apart by `json info`
 * "platform" (or, with no app to answer, by its USB identity and its
 * bootloader: the nRF52840's XIAO-SENSE drive, the ESP32-S3's ROM loader).
 */

/** XIAO nRF52840 Sense running its app (Seeed VID, the app's PID). */
export const NRF52840_APP: SerialPortFilter = { usbVendorId: 0x2886, usbProductId: 0x8045 };
/** Any Seeed XIAO nRF52840 (app or bootloader): only to recognise one picked by mistake. */
export const NRF52840_ANY: SerialPortFilter = { usbVendorId: 0x2886 };
/**
 * ESP32-S3 USB Serial/JTAG (Espressif 303a:1001, in silicon): the same port
 * whether the app runs, crashed, or the chip sits in its ROM download mode
 * (blinky-server hosttools/esp32_flash.py checks the same pair).
 */
export const ESP32S3_USB_JTAG: SerialPortFilter = { usbVendorId: 0x303a, usbProductId: 0x1001 };

export function matchesFilter(info: SerialPortInfo, f: SerialPortFilter): boolean {
  return (
    info.usbVendorId === f.usbVendorId &&
    (f.usbProductId === undefined || info.usbProductId === f.usbProductId)
  );
}
