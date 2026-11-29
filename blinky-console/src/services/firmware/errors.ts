/**
 * Every refusal in the web flasher is a FirmwareError: the UI shows its
 * message verbatim and stops. Nothing in services/firmware substitutes a
 * default or "best effort" value for a failed check (CLAUDE.md: no silent
 * fallbacks).
 */
export class FirmwareError extends Error {
  constructor(message: string) {
    super(message);
    this.name = 'FirmwareError';
  }
}

/**
 * A stop that isn't a fault: the request can't be served for this device yet
 * (an ESP32-S3 over Bluetooth). Nothing was sent to the device; the page
 * shows it as information, not as an error.
 */
export class FirmwareNotice extends FirmwareError {
  constructor(message: string) {
    super(message);
    this.name = 'FirmwareNotice';
  }
}

export function hex32(n: number): string {
  return '0x' + (n >>> 0).toString(16).toUpperCase().padStart(8, '0');
}
