/**
 * FirmwarePage (#firmware) — update ONE device to a stable release, straight
 * from the browser over USB (Bluetooth is built but hidden: BLE_UPDATES_ENABLED;
 * no blinky-server). The page tells the chip apart by itself (`json info`
 * "platform", services/firmware/usbUpdate.ts): an nRF52840 goes through its
 * own signed-OTA path (otaFlash.ts), an ESP32-S3 through esptool over its USB
 * Serial/JTAG (esp32Usb.ts). Releases come from the stable-release mirror the
 * console deploy publishes; every check lives in services/firmware. See
 * blinky-firmware's docs/WEB_FLASHER.md.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { useWakeLock } from '../hooks/useWakeLock';
import type { Confirmation, FlashInfo } from '../services/firmware/deviceGates';
import { FirmwareError, FirmwareNotice } from '../services/firmware/errors';
import { pickEsp32Port, recoverEsp32OverUsb } from '../services/firmware/esp32Usb';
import type { FlashUi, SettleWatch } from '../services/firmware/flashFlow';
import { bleUpdateSupported, updateDevice, type UpdateMethod } from '../services/firmware/otaFlash';
import {
  fetchReleaseIndex,
  hasEsp32Image,
  isOtaRelease,
  loadEsp32Release,
  loadOtaRelease,
  loadVerifiedRelease,
  type ReleaseEntry,
  type ReleaseIndex,
} from '../services/firmware/releases';
import { recoverOverUsb, usbFlashSupported } from '../services/firmware/usbFlash';
import { filesFailed, updateOverUsb } from '../services/firmware/usbUpdate';

type Mode = 'update' | 'recover';

/**
 * Bluetooth updates stay hidden until they work on hardware: from Windows
 * Chrome the bench run had slow GATT operations, a failed write and a device
 * restart (blinky-firmware's docs/WEB_FLASHER.md, open items). The transport and protocol code
 * stays (otaFlash.ts, tested); turn this on only with a passing BLE bench run.
 */
export const BLE_UPDATES_ENABLED = false;

/**
 * Releases offered for a mode. Updates: the nRF52840's signed OTA pair or the
 * ESP32-S3 image (the chip is only known once it is connected). Recovery: any
 * (every release has the nRF52840 UF2).
 */
function selectable(index: ReleaseIndex | null, mode: Mode): ReleaseEntry[] {
  if (!index) return [];
  return mode === 'update'
    ? index.releases.filter(r => isOtaRelease(r) || hasEsp32Image(r))
    : index.releases;
}

/** Which chips a release can go on in this mode, when it isn't both. */
function chipNote(r: ReleaseEntry, mode: Mode): string {
  const nrf = mode === 'recover' || isOtaRelease(r);
  const s3 = hasEsp32Image(r);
  if (nrf && s3) return '';
  return nrf ? ' — nRF52840 only' : ' — ESP32-S3 only';
}

interface LogLine {
  t: number;
  level: 'info' | 'warn' | 'error';
  message: string;
}

interface PendingAsk {
  prompt: string;
  options: { label: string; run: () => void }[];
}

interface PendingConfirm {
  items: Confirmation[];
  resolve: (ok: boolean) => void;
}

type Outcome =
  | { ok: true; info: FlashInfo }
  | { ok: false; error: string }
  | { ok: false; notice: string }
  | null;

function fmtDate(iso: string): string {
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? iso : d.toLocaleDateString();
}

interface FirmwarePageProps {
  onClose?: () => void;
  /**
   * Reports whether an update is running, so the shell keeps this page
   * mounted through hash navigation (Back) until it finishes.
   */
  onActiveChange?: (active: boolean) => void;
}

export function FirmwarePage({ onClose, onActiveChange }: FirmwarePageProps) {
  const [index, setIndex] = useState<ReleaseIndex | null>(null);
  const [indexError, setIndexError] = useState<string | null>(null);
  const [tag, setTag] = useState<string>('');
  const usbOk = usbFlashSupported();
  const bleOk = BLE_UPDATES_ENABLED && bleUpdateSupported();
  const [mode, setMode] = useState<Mode>('update');
  const [method, setMethod] = useState<UpdateMethod>(usbOk ? 'usb' : 'ble');

  const [running, setRunning] = useState(false);
  const [committed, setCommitted] = useState(false);
  const [progress, setProgress] = useState<{ label: string; fraction: number | null } | null>(null);
  const [log, setLog] = useState<LogLine[]>([]);
  const [ask, setAsk] = useState<PendingAsk | null>(null);
  const [confirm, setConfirm] = useState<PendingConfirm | null>(null);
  const [accepted, setAccepted] = useState<Set<number>>(new Set());
  const [outcome, setOutcome] = useState<Outcome>(null);
  const abortRef = useRef<AbortController | null>(null);
  // The last update's first-minute watch, which still holds the device link.
  const settleRef = useRef<SettleWatch | null>(null);

  useWakeLock(running);
  useEffect(() => onActiveChange?.(running), [running, onActiveChange]);
  // Leaving the page ends the watch and releases the port.
  useEffect(() => () => settleRef.current?.stop(), []);

  useEffect(() => {
    fetchReleaseIndex()
      .then(idx => {
        setIndex(idx);
        const offered = selectable(idx, 'update');
        const latest = offered.find(r => r.tag === idx.latest);
        setTag(latest?.tag ?? offered[0]?.tag ?? '');
      })
      .catch(err => setIndexError(err instanceof Error ? err.message : String(err)));
  }, []);

  // Once the device is being written, leaving the page must take a decision.
  useEffect(() => {
    if (!committed) return;
    const onUnload = (e: BeforeUnloadEvent) => {
      e.preventDefault();
      e.returnValue = '';
    };
    window.addEventListener('beforeunload', onUnload);
    return () => window.removeEventListener('beforeunload', onUnload);
  }, [committed]);

  const addLog = useCallback((message: string, level: LogLine['level'] = 'info') => {
    setLog(l => [...l, { t: Date.now(), level, message }]);
  }, []);

  const start = async () => {
    if (!index) return;
    const entry = index.releases.find(r => r.tag === tag);
    if (!entry) return;
    // A new run needs the port: end the previous update's watch first.
    const previous = settleRef.current;
    settleRef.current = null;
    if (previous) {
      previous.stop();
      await previous.done;
    }
    const abort = new AbortController();
    abortRef.current = abort;
    setRunning(true);
    setCommitted(false);
    setOutcome(null);
    setLog([]);

    const ui: FlashUi = {
      signal: abort.signal,
      log: addLog,
      progress: (label, fraction) => setProgress({ label, fraction }),
      committed: () => setCommitted(true),
      settling: watch => {
        settleRef.current = watch;
        void watch.done.then(() => {
          if (settleRef.current === watch) settleRef.current = null;
        });
      },
      confirm: items =>
        new Promise<boolean>(resolve => {
          const finish = (ok: boolean) => {
            abort.signal.removeEventListener('abort', onAbort);
            setConfirm(null);
            resolve(ok);
          };
          const onAbort = () => finish(false);
          abort.signal.addEventListener('abort', onAbort, { once: true });
          setAccepted(new Set());
          setConfirm({ items, resolve: finish });
        }),
      ask: <T,>(prompt: string, options: { label: string; action: () => Promise<T> }[]) =>
        new Promise<T>((resolve, reject) => {
          if (abort.signal.aborted) return reject(new FirmwareError('Cancelled'));
          let settled = false;
          const settle = (fn: () => void) => {
            if (settled) return;
            settled = true;
            abort.signal.removeEventListener('abort', onAbort);
            fn();
          };
          // Cancel stays live while an option's action runs (a picker, a
          // connect). The action may still finish in the background, so each
          // one re-checks the signal right before anything irreversible.
          const onAbort = () => {
            setAsk(null);
            settle(() => reject(new FirmwareError('Cancelled')));
          };
          abort.signal.addEventListener('abort', onAbort, { once: true });
          setProgress(null);
          setAsk({
            prompt,
            options: options.map(o => ({
              label: o.label,
              // Runs inside the click: device pickers need the user gesture.
              run: () => {
                setAsk(null);
                o.action().then(
                  v => settle(() => resolve(v)),
                  e => settle(() => reject(e))
                );
              },
            })),
          });
        }),
    };

    try {
      let info: FlashInfo;
      if (mode === 'recover') {
        ui.progress(`Downloading and checking ${entry.tag}`, null);
        const release = await loadVerifiedRelease(entry).catch(err => {
          throw filesFailed(err);
        });
        addLog(`${entry.version}: UF2 checksum and image layout verified`);
        // Cancel pressed during the download: stop before any device interaction.
        if (abort.signal.aborted) throw new FirmwareError('Cancelled');
        // An nRF52840 shows its XIAO-SENSE drive; an ESP32-S3 has none and is
        // chosen by its USB port, then found through its ROM bootloader.
        info = await recoverOverUsb(release, ui, {
          label: 'No drive: choose its USB port',
          pick: pickEsp32Port,
          recover: port =>
            recoverEsp32OverUsb(
              port,
              entry,
              e => {
                ui.progress(`Downloading and checking the ESP32-S3 image of ${e.tag}`, null);
                return loadEsp32Release(e).catch(err => {
                  throw filesFailed(err);
                });
              },
              ui
            ),
        });
      } else if (method === 'usb') {
        // Connect first: the chip decides which files are downloaded.
        info = await updateOverUsb(entry, index, ui);
      } else {
        info = await updateDevice(
          method,
          async platform => {
            ui.progress(`Downloading and checking ${entry.tag}`, null);
            const release = await loadOtaRelease(entry, undefined, platform).catch(err => {
              throw filesFailed(err);
            });
            addLog(
              `${entry.version}: checksums and signed manifest verified (${release.image.length} bytes)`
            );
            return release;
          },
          index,
          ui
        );
      }
      addLog(`Done: ${info.device.name ?? info.device.id} is running ${entry.version}`);
      setOutcome({ ok: true, info });
    } catch (err) {
      const message = err instanceof Error ? err.message : String(err);
      if (err instanceof FirmwareNotice) {
        addLog(message);
        setOutcome({ ok: false, notice: message });
      } else {
        addLog(message, 'error');
        setOutcome({ ok: false, error: message });
      }
    } finally {
      setRunning(false);
      setCommitted(false);
      setProgress(null);
      setAsk(null);
      setConfirm(null);
      abortRef.current = null;
    }
  };

  const copyLog = () => {
    const text = log
      .map(l => `${new Date(l.t).toISOString()} ${l.level.toUpperCase()} ${l.message}`)
      .join('\n');
    void navigator.clipboard?.writeText(text);
  };

  const offered = selectable(index, mode);
  const selected = offered.find(r => r.tag === tag) ?? null;
  const methodOk = mode === 'recover' ? usbOk : method === 'usb' ? usbOk : bleOk;

  return (
    <div className="rec-page fw-page">
      <header className="rec-header">
        {onClose && (
          <button className="btn btn-small" onClick={onClose} disabled={running}>
            ← Back
          </button>
        )}
        <h1 className="rec-title">Firmware Update</h1>
      </header>

      {!usbOk && !bleOk && (
        <div className="shell-warning">
          This browser can&apos;t talk to devices. Use Chrome or Edge on a computer, and connect the
          device with a USB cable. Phones and tablets aren&apos;t supported yet.
        </div>
      )}
      {indexError && (
        <div className="shell-warning">Could not load the release list: {indexError}</div>
      )}
      {index && !index.latest && (
        <div className="shell-warning">No stable firmware release has been published yet.</div>
      )}

      {index?.latest && mode === 'update' && offered.length === 0 && (
        <div className="shell-warning">
          None of the published releases can be installed from the browser yet: they were released
          before signed updates and before ESP32-S3 builds.
        </div>
      )}

      {index?.latest && (
        <section className="fw-setup">
          <label className="fw-field">
            <span>Release</span>
            <select value={tag} onChange={e => setTag(e.target.value)} disabled={running}>
              {offered.map(r => (
                <option key={r.tag} value={r.tag}>
                  {r.tag}
                  {r.tag === index.latest ? ' — latest stable' : ''} ({fmtDate(r.published_at)})
                  {chipNote(r, mode)}
                </option>
              ))}
            </select>
          </label>
          {selected && (
            <a className="fw-notes" href={selected.url} target="_blank" rel="noreferrer">
              Release notes for {selected.tag}
            </a>
          )}

          {mode === 'update' && BLE_UPDATES_ENABLED && (
            <div className="fw-field" role="radiogroup" aria-label="Connection">
              <span>Connection</span>
              <div className="fw-choices">
                <label>
                  <input
                    type="radio"
                    checked={method === 'usb'}
                    disabled={running || !usbOk}
                    onChange={() => setMethod('usb')}
                  />
                  USB cable{!usbOk && ' (Chrome or Edge on a computer)'}
                </label>
                <label>
                  <input
                    type="radio"
                    checked={method === 'ble'}
                    disabled={running || !bleOk}
                    onChange={() => setMethod('ble')}
                  />
                  Bluetooth{!bleOk && ' (not available in this browser)'}
                </label>
              </div>
            </div>
          )}

          <label className="rec-toggle">
            <input
              type="checkbox"
              checked={mode === 'recover'}
              disabled={running}
              onChange={e => {
                const next: Mode = e.target.checked ? 'recover' : 'update';
                setMode(next);
                const list = selectable(index, next);
                if (!list.some(r => r.tag === tag)) {
                  setTag(list.find(r => r.tag === index.latest)?.tag ?? list[0]?.tag ?? '');
                }
              }}
            />
            Device won&apos;t start, or is stuck in update mode (shows a USB drive named XIAO-SENSE)
          </label>

          {!running && (
            <button
              className="btn btn-primary rec-big"
              disabled={!methodOk || !selected}
              onClick={() => void start()}
            >
              {mode === 'recover' ? `Install ${tag}` : `Update to ${tag}`}
            </button>
          )}
          {running && !committed && (
            <button className="btn" onClick={() => abortRef.current?.abort()}>
              Cancel
            </button>
          )}
        </section>
      )}

      {committed && running && (
        <div className="shell-warning">
          Updating — keep this page open and the device powered until it finishes.
        </div>
      )}

      {progress && (
        <div className="fw-progress">
          <div>{progress.label}</div>
          {progress.fraction !== null && <progress max={1} value={progress.fraction} />}
        </div>
      )}

      {confirm && (
        <section className="fw-confirm">
          <h2>Before updating</h2>
          {confirm.items.map((c, i) => (
            <label key={i} className="rec-toggle">
              <input
                type="checkbox"
                checked={accepted.has(i)}
                onChange={e =>
                  setAccepted(s => {
                    const n = new Set(s);
                    if (e.target.checked) n.add(i);
                    else n.delete(i);
                    return n;
                  })
                }
              />
              {c.message}
            </label>
          ))}
          <div className="fw-actions">
            <button
              className="btn btn-primary"
              disabled={accepted.size !== confirm.items.length}
              onClick={() => confirm.resolve(true)}
            >
              Continue
            </button>
            <button className="btn" onClick={() => confirm.resolve(false)}>
              Cancel
            </button>
          </div>
        </section>
      )}

      {ask && (
        <section className="fw-ask">
          <p>{ask.prompt}</p>
          <div className="fw-actions">
            {ask.options.map((o, i) => (
              <button
                key={o.label}
                className={`btn${i === 0 ? ' btn-primary rec-big' : ''}`}
                onClick={o.run}
              >
                {o.label}
              </button>
            ))}
          </div>
        </section>
      )}

      {outcome?.ok && (
        <div className="fw-result fw-result-ok">
          Updated: {outcome.info.device.name ?? outcome.info.device.id} is running{' '}
          {outcome.info.version}.
        </div>
      )}
      {outcome && !outcome.ok && 'error' in outcome && (
        <div className="fw-result fw-result-bad">{outcome.error}</div>
      )}
      {outcome && !outcome.ok && 'notice' in outcome && (
        <div className="fw-result">{outcome.notice}</div>
      )}

      {log.length > 0 && (
        <section className="fw-log">
          <div className="fw-log-head">
            <h2>Log</h2>
            <button className="btn btn-small" onClick={copyLog}>
              Copy
            </button>
          </div>
          <ol>
            {log.map((l, i) => (
              <li key={i} className={`fw-log-${l.level}`}>
                {l.message}
              </li>
            ))}
          </ol>
        </section>
      )}
    </div>
  );
}
