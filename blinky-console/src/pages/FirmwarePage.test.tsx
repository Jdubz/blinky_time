import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';
import { FirmwarePage } from './FirmwarePage';
import * as releases from '../services/firmware/releases';
import * as ota from '../services/firmware/otaFlash';
import * as usb from '../services/firmware/usbFlash';
import * as usbUpdate from '../services/firmware/usbUpdate';
import { FirmwareNotice } from '../services/firmware/errors';
import type { ReleaseEntry, ReleaseIndex, VerifiedRelease } from '../services/firmware/releases';

vi.mock('../services/firmware/releases', async importOriginal => ({
  ...(await importOriginal<typeof releases>()),
  fetchReleaseIndex: vi.fn(),
  loadOtaRelease: vi.fn(),
  loadVerifiedRelease: vi.fn(),
}));
vi.mock('../services/firmware/otaFlash', async importOriginal => ({
  ...(await importOriginal<typeof ota>()),
  bleUpdateSupported: () => true,
  updateDevice: vi.fn(),
}));
vi.mock('../services/firmware/usbFlash', async importOriginal => ({
  ...(await importOriginal<typeof usb>()),
  usbFlashSupported: () => true,
  recoverOverUsb: vi.fn(),
}));
vi.mock('../services/firmware/usbUpdate', async importOriginal => ({
  ...(await importOriginal<typeof usbUpdate>()),
  updateOverUsb: vi.fn(),
}));

function release(tag: string, signed = true, s3 = false): ReleaseEntry {
  const file = (ext: string) => ({ path: `${tag}/f.${ext}`, sha256: '0'.repeat(64) });
  const files = signed
    ? { hex: file('hex'), uf2: file('uf2'), bin: file('bin'), otam: file('otam') }
    : { hex: file('hex'), uf2: file('uf2') };
  return {
    tag,
    build: Number(tag.slice(1)),
    version: `${tag}-aaaaaaaa`,
    git_sha: 'a'.repeat(40),
    settings_version: 70,
    device_version: 1,
    published_at: '2026-10-01T00:00:00Z',
    url: `https://github.com/x/y/releases/tag/${tag}`,
    files: s3 ? { ...files, esp32s3: file('bin') } : files,
  };
}

// b217 is newer but not Latest; b213 predates signed updates.
const index: ReleaseIndex = {
  schema: 1,
  latest: 'b216',
  releases: [release('b217'), release('b216'), release('b213', false)],
};

const options = () =>
  Array.from((screen.getByRole('combobox') as HTMLSelectElement).options, o => o.value);

beforeEach(() => vi.clearAllMocks());

describe('FirmwarePage', () => {
  it('defaults to the latest stable release and offers only signed releases for updates', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    render(<FirmwarePage />);
    expect(await screen.findByRole('button', { name: 'Update to b216' })).toBeInTheDocument();
    expect((screen.getByRole('combobox') as HTMLSelectElement).value).toBe('b216');
    expect(options()).toEqual(['b217', 'b216']);
  });

  it('offers a release with the ESP32-S3 image for updates, and says which chips each fits', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue({
      schema: 1,
      latest: 'b241',
      releases: [release('b241', false, true), release('b240', true, true), release('b216')],
    });
    render(<FirmwarePage />);
    await screen.findByRole('button', { name: 'Update to b241' });
    expect(options()).toEqual(['b241', 'b240', 'b216']);
    const text = Array.from(
      (screen.getByRole('combobox') as HTMLSelectElement).options,
      o => o.textContent
    );
    expect(text[0]).toMatch(/ESP32-S3 only/);
    expect(text[1]).not.toMatch(/only/);
    expect(text[2]).toMatch(/nRF52840 only/);
  });

  it('offers every release, signed or not, for recovery over USB', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    render(<FirmwarePage />);
    await screen.findByRole('button', { name: 'Update to b216' });
    fireEvent.click(screen.getByRole('checkbox', { name: /stuck in update mode/ }));
    expect(options()).toEqual(['b217', 'b216', 'b213']);
    expect(screen.queryByRole('radiogroup', { name: 'Connection' })).not.toBeInTheDocument();
  });

  it('says so when no published release supports browser updates yet', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue({
      schema: 1,
      latest: 'b213',
      releases: [release('b213', false)],
    });
    render(<FirmwarePage />);
    expect(await screen.findByText(/released before signed updates/)).toBeInTheDocument();
    expect(screen.getByRole('button', { name: /Update to/ })).toBeDisabled();
  });

  it('refuses to offer an update when no stable release exists', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue({
      schema: 1,
      latest: null,
      releases: [],
    });
    render(<FirmwarePage />);
    expect(await screen.findByText(/No stable firmware release/)).toBeInTheDocument();
    expect(screen.queryByRole('button', { name: /Update to/ })).not.toBeInTheDocument();
  });

  it('shows why the release list could not load', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockRejectedValue(new Error('HTTP 500'));
    render(<FirmwarePage />);
    expect(
      await screen.findByText(/Could not load the release list: HTTP 500/)
    ).toBeInTheDocument();
  });

  it('never reaches the device when the recovery files fail verification', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    vi.mocked(releases.loadVerifiedRelease).mockRejectedValue(new Error('sha256 mismatch'));
    render(<FirmwarePage />);
    await screen.findByRole('button', { name: 'Update to b216' });
    fireEvent.click(screen.getByRole('checkbox', { name: /stuck in update mode/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Install b216' }));
    await waitFor(() =>
      expect(
        screen.getAllByText(/did not pass their checks.*sha256 mismatch/).length
      ).toBeGreaterThan(0)
    );
    expect(usb.recoverOverUsb).not.toHaveBeenCalled();
  });

  it('updates over USB, chip detected by the service, and offers no Bluetooth option', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    vi.mocked(usbUpdate.updateOverUsb).mockResolvedValue({
      version: 'b216-aaaaaaaa',
      device: { configured: true, id: 'porkpie_hat', name: 'Hat' },
    } as never);
    render(<FirmwarePage />);
    await screen.findByRole('button', { name: 'Update to b216' });
    expect(screen.queryByRole('radio', { name: /Bluetooth/ })).toBeNull();
    expect(screen.queryByText(/Bluetooth/)).toBeNull();
    // No chip-type choice anywhere: the page detects it.
    expect(screen.getAllByRole('combobox')).toHaveLength(1); // the release, nothing else
    expect(screen.queryAllByRole('radio')).toHaveLength(0);
    fireEvent.click(screen.getByRole('button', { name: 'Update to b216' }));
    expect(await screen.findByText(/Updated: Hat is running b216-aaaaaaaa/)).toBeInTheDocument();
    expect(vi.mocked(usbUpdate.updateOverUsb).mock.calls[0][0].tag).toBe('b216');
    expect(ota.updateDevice).not.toHaveBeenCalled();
  });

  it('shows a notice, not an error, when the chip is not served yet', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    vi.mocked(usbUpdate.updateOverUsb).mockRejectedValue(
      new FirmwareNotice("Bluetooth update isn't available for this chip yet")
    );
    const { container } = render(<FirmwarePage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Update to b216' }));
    await waitFor(() => expect(container.querySelector('.fw-result')).not.toBeNull());
    expect(container.querySelector('.fw-result-bad')).toBeNull();
    expect(container.querySelector('.fw-log-error')).toBeNull();
    expect(container.querySelector('.fw-result')!.textContent).toMatch(/isn't available/);
  });

  it('recovery offers the ESP32-S3 port route beside the drive', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    vi.mocked(releases.loadVerifiedRelease).mockResolvedValue({
      entry: release('b216'),
      uf2: new Uint8Array(4),
    } as unknown as VerifiedRelease);
    vi.mocked(usb.recoverOverUsb).mockResolvedValue({
      version: 'b216-aaaaaaaa',
      device: { configured: true, id: 'porkpie_hat', name: 'Hat' },
    } as never);
    render(<FirmwarePage />);
    await screen.findByRole('button', { name: 'Update to b216' });
    fireEvent.click(screen.getByRole('checkbox', { name: /won't start/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Install b216' }));
    await screen.findByText(/Updated: Hat is running b216-aaaaaaaa/);
    const route = vi.mocked(usb.recoverOverUsb).mock.calls[0][2];
    expect(route?.label).toMatch(/No drive/);
    expect(typeof route?.recover).toBe('function');
  });

  it("ends the last update's first-minute watch before a new run and when leaving", async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    const watches: { stop: ReturnType<typeof vi.fn>; done: Promise<void> }[] = [];
    const order: string[] = [];
    vi.mocked(usbUpdate.updateOverUsb).mockImplementation(async (_e, _i, u) => {
      order.push('update');
      // Running until stopped, like the real watch.
      let finish = () => {};
      const done = new Promise<void>(r => (finish = r));
      const w = {
        stop: vi.fn(() => {
          order.push('stop');
          finish();
        }),
        done,
      };
      watches.push(w);
      u.settling?.(w);
      return {
        version: 'b216-aaaaaaaa',
        device: { configured: true, id: 'porkpie_hat', name: 'Hat' },
      } as never;
    });
    const { unmount } = render(<FirmwarePage />);
    fireEvent.click(await screen.findByRole('button', { name: 'Update to b216' }));
    await screen.findByText(/Updated: Hat is running b216-aaaaaaaa/);
    fireEvent.click(screen.getByRole('button', { name: 'Update to b216' }));
    await waitFor(() => expect(watches).toHaveLength(2));
    expect(order).toEqual(['update', 'stop', 'update']);
    await screen.findByText(/Updated: Hat is running b216-aaaaaaaa/);
    unmount();
    expect(watches[1].stop).toHaveBeenCalled();
  });

  it('Cancel during the recovery download stops before any device interaction', async () => {
    vi.mocked(releases.fetchReleaseIndex).mockResolvedValue(index);
    let finishDownload: (r: VerifiedRelease) => void = () => {};
    vi.mocked(releases.loadVerifiedRelease).mockReturnValue(
      new Promise(resolve => {
        finishDownload = resolve;
      })
    );
    render(<FirmwarePage />);
    await screen.findByRole('button', { name: 'Update to b216' });
    fireEvent.click(screen.getByRole('checkbox', { name: /stuck in update mode/ }));
    fireEvent.click(screen.getByRole('button', { name: 'Install b216' }));
    fireEvent.click(await screen.findByRole('button', { name: 'Cancel' }));
    finishDownload({
      entry: release('b216'),
      uf2: new Uint8Array(4),
    } as unknown as VerifiedRelease);
    await waitFor(() => expect(screen.getAllByText('Cancelled').length).toBeGreaterThan(0));
    expect(usb.recoverOverUsb).not.toHaveBeenCalled();
  });
});
