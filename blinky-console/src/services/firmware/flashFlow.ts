import {
  postFlashCheck,
  preflightBlockers,
  requiredConfirmations,
  STABLE_UPTIME_MS,
  uptimeWaitMs,
  type Confirmation,
  type FlashInfo,
} from './deviceGates';
import type { DeviceLink } from './deviceLink';
import { FirmwareError } from './errors';
import type { ReleaseEntry, ReleaseIndex } from './releases';

/**
 * The page-facing side of a flash. Browsers only open device pickers (USB
 * port, bootloader drive, INFO_UF2.TXT) from a click, so every picker is
 * behind `ask`: the UI shows the prompt and runs the chosen option's action
 * inside the click handler.
 */
export interface FlashUi {
  log(message: string, level?: 'info' | 'warn' | 'error'): void;
  /** fraction in [0, 1], or null for "working, no estimate". */
  progress(label: string, fraction: number | null): void;
  ask<T>(prompt: string, options: { label: string; action: () => Promise<T> }[]): Promise<T>;
  /** Show these confirmations; resolve true only if the operator accepted all of them. */
  confirm(items: Confirmation[]): Promise<boolean>;
  /**
   * The point of no return is passed: from here the page must stay open
   * (wake lock, unload warning) and cancel is no longer offered.
   */
  committed(): void;
  /**
   * The update is done and reported, but the first minute is still being
   * watched on the still-open link. The page must stop() it (and await
   * done, which closes the link) before another run opens the port, and
   * when it unmounts.
   */
  settling?(watch: SettleWatch): void;
  readonly signal: AbortSignal;
}

export interface SettleWatch {
  /** Settles when the watch ends and its link is closed; never rejects. */
  readonly done: Promise<void>;
  /** End the watch early, quietly (a new run, or the page closing). */
  stop(): void;
}

export const sleep = (ms: number, signal?: AbortSignal) =>
  new Promise<void>((resolve, reject) => {
    const t = setTimeout(resolve, ms);
    signal?.addEventListener('abort', () => {
      clearTimeout(t);
      reject(new FirmwareError('Cancelled'));
    });
  });

export function checkAborted(ui: FlashUi): void {
  if (ui.signal.aborted) throw new FirmwareError('Cancelled');
}

/**
 * Open a connection inside a prompt's action. Cancel can land while the
 * browser's picker or the open is still pending; the prompt has already
 * rejected by then, so a connection that opens afterwards is closed here,
 * not leaked.
 */
export async function openUnlessCancelled(
  open: () => Promise<void>,
  close: () => Promise<void>,
  ui: FlashUi
): Promise<void> {
  await open();
  if (ui.signal.aborted) {
    await close();
    throw new FirmwareError('Cancelled');
  }
}

/**
 * Everything before the device is touched: identity and config gates,
 * operator confirmations, and the reboot-counter uptime window. Returns the
 * `json info` snapshot the post-flash checks compare against.
 */
export async function preflight(
  link: DeviceLink,
  release: { entry: ReleaseEntry },
  index: ReleaseIndex,
  ui: FlashUi
): Promise<FlashInfo> {
  let info = await link.info();
  ui.log(
    `Device: ${info.device.name ?? info.device.id ?? '?'} (${info.device.id ?? 'no id'}), ` +
      `sn ${info.sn}, firmware ${info.version}, up ${Math.round(info.millis / 1000)}s`
  );
  const blockers = preflightBlockers(info);
  if (blockers.length)
    throw new FirmwareError(`This device can't be updated here: ${blockers.join('; ')}`);

  const confirmations = requiredConfirmations(info, release.entry, index);
  if (confirmations.length && !(await ui.confirm(confirmations))) {
    throw new FirmwareError('Cancelled');
  }

  // `ota commit` ends in a reset. Wait out the 60-second rule (PREFLIGHT_UPTIME_MS).
  for (let wait = uptimeWaitMs(info); wait > 0; wait = uptimeWaitMs(info)) {
    ui.progress(
      `Waiting for the device to settle (${Math.ceil(wait / 1000)}s left — don't unplug or reset it)`,
      null
    );
    await sleep(Math.min(wait + 500, 10_000), ui.signal);
    const next = await link.info();
    if (next.millis < info.millis) {
      throw new FirmwareError(
        'The device restarted while waiting. Leave it running for a few minutes, then try again.'
      );
    }
    info = next;
  }
  checkAborted(ui);
  return info;
}

/**
 * deploy_local.py steps 7–9 after the device is back on its app: verify it
 * is the same configured device on exactly the expected version with BLE up
 * (BEFORE `save`, which would hang on a half-up SoftDevice), and restore
 * runtime settings + save as every fleet deploy does.
 *
 * Unlike deploy_local.py, it doesn't hold the operator until markStable():
 * it returns once the device is verified and saved, and watches the first
 * minute in the background (watchFirstMinute), reporting only a restart.
 * Owns the link: `close` runs when the watch ends, or right away on failure.
 *
 * `erased`: the whole chip was erased first (ESP32-S3 recovery), so it comes
 * back unconfigured on default settings: that is reported, not failed, and
 * there are no saved settings to restore.
 */
export async function finishAfterFlash(
  link: DeviceLink,
  before: FlashInfo | null,
  expectedVersion: string,
  ui: FlashUi,
  close: () => Promise<void>,
  opts: { erased?: boolean } = {}
): Promise<FlashInfo> {
  let after: FlashInfo;
  try {
    after = await verifyAndSave(link, before, expectedVersion, ui, opts.erased ?? false);
  } catch (err) {
    await close();
    throw err;
  }
  const stopper = new AbortController();
  const done = watchFirstMinute(link, after.millis, ui, close, stopper.signal);
  ui.settling?.({ done, stop: () => stopper.abort() });
  return after;
}

async function verifyAndSave(
  link: DeviceLink,
  before: FlashInfo | null,
  expectedVersion: string,
  ui: FlashUi,
  erased: boolean
): Promise<FlashInfo> {
  ui.progress('Checking the updated device', null);
  const after = await link.info();
  // A recovery (device found already in its bootloader) has no "before":
  // identity can't be compared, everything else still is.
  const { failures, warnings } = postFlashCheck(before ?? after, after, expectedVersion, {
    erased,
  });
  warnings.forEach(w => ui.log(w, 'warn'));
  if (failures.length) throw new FirmwareError(`The update did not verify: ${failures.join('; ')}`);
  ui.log(`Device reports ${after.version}`);
  if (erased) {
    ui.log('The chip was erased, so its runtime settings are the release defaults already');
    return after;
  }

  await link.command('restore_runtime_settings');
  await link.command('save');
  ui.log('Runtime settings restored to the release defaults and saved');
  return after;
}

/**
 * After the page reports success: keep polling until the device passes
 * markStable (75 s of uptime) and say something only if it restarts. An
 * early unplug is a power-on reset, which the reboot counter doesn't count
 * (only watchdog/lockup resets do), and a firmware that crashes before SafeBootWatchdog::begin() is caught by the
 * bootloader's handshake watchdog, so this is a report, not a gate.
 */
export async function watchFirstMinute(
  link: DeviceLink,
  startMillis: number,
  ui: Pick<FlashUi, 'log'>,
  close: () => Promise<void>,
  signal?: AbortSignal
): Promise<void> {
  const left = Math.ceil((STABLE_UPTIME_MS - startMillis) / 1000);
  if (left > 0) ui.log(`Leave it powered for about ${left}s more while the new firmware settles`);
  try {
    for (let up = startMillis; up < STABLE_UPTIME_MS; ) {
      await sleep(Math.min(STABLE_UPTIME_MS - up + 1000, 5000), signal);
      const now = await link.info();
      if (signal?.aborted) return;
      if (now.millis < up) {
        ui.log(
          `The device restarted ${Math.round(now.millis / 1000)}s ago, during its first minute on the ` +
            'new firmware. Leave it powered and contact support before trying again.',
          'error'
        );
        return;
      }
      up = now.millis;
    }
    ui.log('The new firmware passed its first minute');
  } catch (err) {
    if (signal?.aborted) return; // stopped by the page: say nothing
    // Unplugged, or the port went away: the update itself is done.
    ui.log(
      `Stopped watching the first minute (${err instanceof Error ? err.message : String(err)})`,
      'warn'
    );
  } finally {
    await close();
  }
}
