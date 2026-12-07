import { expect, test, type Page } from '@playwright/test';
import { execFileSync } from 'node:child_process';
import { createHash, randomBytes } from 'node:crypto';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { createServer, type Server } from 'node:http';
import type { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

// The Linux client on the website (handoff_linux.md round 8, 9.4, L8-01 and L8-03), against the
// real API on the private PostgreSQL that scripts/test-payment-web.py starts:
//   1. the Linux card with published packages: buttons, SHA-256, the server commands;
//   2. the whole release chain: the packaging scripts' own entry sheet (scripts/download_entry.py)
//      → the console's form → publish → the download page → the site's stable download path, fetched
//      the way the copied command does (curl: no page wanted, redirects followed) → the bytes match
//      the page's SHA-256 → withdrawn: the same command fails with 404, a browser goes to the card.
// The package is a random stand-in served from this machine's loopback (http is accepted there
// outside production, handoff_download.md D7); the real packages' sheet is checked by the Linux CI
// (scripts/test-native-linux.py --suite package, L5-02.download_entry).
type Fixture = {
  api: string;
  control: string;
  password: string;
  emails: Record<'dlroot', string>;
};

let fixture: Fixture;
test.beforeAll(async () => {
  const filename = process.env.PAYMENT_FIXTURE;
  if (!filename?.startsWith('/tmp/vpn-payment-'))
    throw new Error('Private payment fixture required');
  fixture = JSON.parse(await readFile(filename, 'utf8')) as Fixture;
});

async function downloads(set: 'base' | 'linux') {
  const response = await fetch(`${fixture.api}/fixture/downloads?set=${set}`, {
    method: 'POST',
    headers: { 'X-Acceptance-Control': fixture.control },
  });
  if (response.status !== 204) throw new Error(`fixture downloads ${set}: ${response.status}`);
}

async function shot(page: Page, name: string) {
  const dir = `${process.env.PAYMENT_OUTPUTS ?? 'test-results'}/screens`;
  await mkdir(dir, { recursive: true });
  await page.screenshot({ path: `${dir}/${name}.png`, animations: 'disabled', fullPage: true });
}

const card = (page: Page) =>
  page.locator('[data-testid="download-platform"][data-platform="linux"]');
const sha = (s: string) => s.repeat(32);
const curl = { accept: '*/*', 'user-agent': 'curl/8.5.0' };
const browserLike = { accept: 'text/html,application/xhtml+xml,*/*;q=0.8' };
// The download cache of the fixture's website process is one second (DOWNLOADS_CACHE_MS).
const settle = (page: Page) => page.waitForTimeout(1500);

test.describe.configure({ mode: 'serial' });

test('the Linux card: buttons, SHA-256 and the server commands on the site’s own path', async ({
  page,
  baseURL,
}) => {
  await downloads('linux');
  await settle(page);
  await page.goto('/download');
  const linux = card(page);
  await expect(linux.getByTestId('download-version')).toHaveText('版本 1.0.0');
  // One heading per family of systems, in the catalogue's order; under each, one button per device.
  const systems = linux.getByTestId('download-system');
  await expect(systems).toHaveCount(3);
  expect(await systems.evaluateAll((all) => all.map((e) => e.getAttribute('data-format')))).toEqual(
    ['deb', 'rpm', 'tar.gz'],
  );
  await expect(systems.nth(0)).toContainText('Ubuntu / Debian');
  await expect(systems.nth(0)).toContainText('Ubuntu 22.04 及以上、Debian 12 及以上');
  await expect(systems.nth(1)).toContainText('Fedora / Rocky / AlmaLinux / openSUSE');
  await expect(systems.nth(2)).toContainText('其他发行版');
  await expect(systems.nth(0).getByTestId('download-button')).toHaveText([
    '下载 x64 版（51.8 MB）',
    '下载 ARM64 版（46.0 MB）',
  ]);
  await expect(systems.nth(1).getByTestId('download-button')).toHaveText([
    '下载 x64 版（51.9 MB）',
  ]);
  await expect(systems.nth(2).getByTestId('download-button')).toHaveText([
    '下载 x64 版（57.5 MB）',
  ]);
  // The recommended device of each family is the filled button.
  for (const [key, variant] of [
    ['x64/deb', 'filled'],
    ['arm64/deb', 'light'],
    ['x64/rpm', 'filled'],
    ['x64/tar.gz', 'filled'],
  ])
    await expect(
      linux.locator(`[data-testid="download-button"][data-file="${key}"]`),
    ).toHaveAttribute('data-variant', variant);
  await expect(linux.getByTestId('download-sha').first()).toContainText(
    'SHA-256（Ubuntu / Debian · x64）',
  );
  await expect(linux.getByTestId('linux-which')).toContainText('uname -m');
  await expect(linux.getByTestId('download-button').first()).toHaveAttribute(
    'href',
    '/download/get/linux/x64/deb',
  );
  await expect(linux.getByTestId('download-sha')).toHaveCount(4);
  await expect(linux.getByTestId('download-guide-link')).toHaveAttribute('href', '/guide/linux');
  await expect(linux).toContainText('使用 systemd 的 Linux');

  // The commands name this page's own origin and the stable path, check before they install.
  const commands = linux.getByTestId('linux-command');
  await expect(commands).toHaveCount(4);
  const deb = linux.locator('[data-testid="linux-command"][data-file="x64/deb"]');
  const text = await deb.locator('pre').innerText();
  expect(text.split('\n')).toEqual([
    `curl -fL -o AsterLink-1.0.0-linux-x64.deb '${baseURL}/download/get/linux/x64/deb'`,
    `echo '${sha('a1')}  AsterLink-1.0.0-linux-x64.deb' | sha256sum -c`,
    'sudo apt install --no-install-recommends ./AsterLink-1.0.0-linux-x64.deb',
  ]);
  const tar = await linux
    .locator('[data-testid="linux-command"][data-file="x64/tar.gz"] pre')
    .innerText();
  expect(tar).toContain('sudo ./AsterLink-1.0.0-linux-x64/install.sh');
  const all = (await commands.locator('pre').allInnerTexts()).join('\n');
  expect(all).not.toContain('downloads.example.test');
  expect(all).not.toMatch(/\|\s*(sudo\s+)?(ba)?sh\b/);
  // The withdrawn arm64 rpm is neither a button nor a command, and its path leads nowhere.
  await expect(linux.locator('[data-file="arm64/rpm"]')).toHaveCount(0);
  const withdrawn = await page.request.get('/download/get/linux/arm64/rpm', {
    maxRedirects: 0,
    headers: curl,
  });
  expect(withdrawn.status()).toBe(404);

  // Copy puts exactly the shown commands on the clipboard.
  await page.context().grantPermissions(['clipboard-read', 'clipboard-write']);
  await deb.getByRole('button', { name: '复制命令' }).click();
  await expect(deb.getByRole('button', { name: '已复制' })).toBeVisible();
  expect(await page.evaluate(() => navigator.clipboard.readText())).toBe(text);

  // A phone keeps the commands inside the screen.
  await page.setViewportSize({ width: 375, height: 812 });
  await page.reload();
  const box = await card(page).getByTestId('linux-commands').boundingBox();
  expect(box!.x + box!.width).toBeLessThanOrEqual(375);
  // Nothing in a command scrolls sideways or is cut off, and the copy buttons show their whole label.
  expect(
    await card(page)
      .locator(
        '[data-testid="linux-command"] pre, [data-testid="linux-command"] .mantine-Button-label',
      )
      .evaluateAll((all) =>
        all
          .filter((e) => e.scrollWidth > e.clientWidth + 1)
          .map((e) => e.textContent?.slice(0, 40)),
      ),
  ).toEqual([]);
  await shot(page, 'download-linux-375');
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.goto('/download#linux');
  await shot(page, 'download-linux');
});

test('L8-03: console entry from the packaging sheet → site download path → SHA-256 verified', async ({
  page,
  baseURL,
}) => {
  await downloads('base');
  // The release folder: one package stand-in, and the entry sheet written by the packaging scripts'
  // own writer from the file itself (hash and size computed there, as scripts/package-native-linux.py does).
  const dir = await mkdtemp(join(tmpdir(), 'asterlink-linux-release-'));
  const name = 'AsterLink-1.0.0-linux-x64.deb';
  const bytes = randomBytes(3 * 1024 * 1024 + 4321);
  await writeFile(join(dir, name), bytes);
  execFileSync(
    'python3',
    [
      '-I',
      '-c',
      `import hashlib, os, sys
sys.path.insert(0, sys.argv[1])
import download_entry
path = os.path.join(sys.argv[2], sys.argv[3])
data = open(path, 'rb').read()
download_entry.write(sys.argv[2], [{'platform': 'linux', 'arch': 'x64', 'format': 'deb', 'app_version': '1.0.0',
    'file': sys.argv[3], 'sha256': hashlib.sha256(data).hexdigest(), 'size_bytes': len(data)}],
    note='Linux 的 .deb（Ubuntu / Debian）、.rpm（Fedora / Rocky / AlmaLinux / openSUSE）、.tar.gz（其他发行版）各占一条。')`,
      join(process.cwd(), '..', 'scripts'),
      dir,
      name,
    ],
    { stdio: 'pipe' },
  );
  const sheet = await readFile(join(dir, 'download-entry.txt'), 'utf8');
  const field = (label: string) => new RegExp(`^${label}：(.+)$`, 'm').exec(sheet)?.[1] ?? '';
  const entry = {
    platform: field('平台'),
    arch: field('架构'),
    system: field('适用系统'),
    version: field('版本号'),
    sha: field('SHA-256'),
    size: field('文件大小（字节）'),
  };
  expect(entry).toEqual({
    platform: 'linux',
    arch: 'x64',
    system: 'Ubuntu / Debian（.deb）',
    version: '1.0.0',
    sha: createHash('sha256').update(bytes).digest('hex'),
    size: String(bytes.length),
  });

  // The "public address": a file server on this machine's loopback.
  const server: Server = createServer(async (request, response) => {
    if (request.url !== `/${name}`) {
      response.writeHead(404).end();
      return;
    }
    response.writeHead(200, {
      'Content-Type': 'application/vnd.debian.binary-package',
      'Content-Length': String(bytes.length),
    });
    response.end(bytes);
  });
  await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', resolve));
  const fileURL = `http://127.0.0.1:${(server.address() as AddressInfo).port}/${name}`;

  try {
    // The administrator copies the sheet into the console's form and publishes.
    await page.goto('/login');
    await page.getByLabel('邮箱地址').fill(fixture.emails.dlroot);
    await page.locator('input[type="password"]').fill(fixture.password);
    await page.getByRole('button', { name: '登录', exact: true }).click();
    await expect(page).toHaveURL(/\/dashboard$/);
    await page.goto('/admin/console/downloads');
    await page.getByRole('button', { name: '添加 Linux' }).click();
    const dialog = page.getByRole('dialog');
    await expect(dialog).toContainText('添加 Linux 下载');
    await dialog.getByLabel('架构', { exact: true }).click();
    await page.getByRole('option', { name: entry.arch, exact: true }).click();
    // Linux files are filed by the systems they install on, with the sheet's own words.
    await dialog.getByLabel('适用系统', { exact: true }).click();
    await page.getByRole('option', { name: entry.system, exact: true }).click();
    await dialog.getByLabel('版本号').fill(entry.version);
    await dialog.getByLabel('下载地址').fill(fileURL);
    await dialog.getByLabel('SHA-256', { exact: true }).fill(entry.sha);
    await dialog.getByLabel('文件大小（字节）').fill(entry.size);
    await dialog.getByRole('button', { name: '保存' }).click();
    await expect(dialog).toBeHidden();
    const row = page.locator('[data-testid="download-row"][data-variant="linux/x64/deb"]');
    await expect(row).toContainText('未上架');
    await row.getByRole('switch').click();
    await expect(row).toContainText('已上架');
    await settle(page);

    // The website: the card now offers it, with the sheet's hash and a command on the site path.
    await page.goto('/download');
    const linux = card(page);
    await expect(linux.getByTestId('download-system')).toHaveText([/^Ubuntu \/ Debian/]);
    await expect(linux.getByTestId('download-button')).toHaveText(['下载 x64 版（3.0 MB）']);
    const shown = (await linux.getByTestId('download-sha').locator('pre').innerText()).replace(
      /\s+/g,
      '',
    );
    expect(shown).toBe(entry.sha);
    const lines = (
      await linux.locator('[data-testid="linux-command"][data-file="x64/deb"] pre').innerText()
    ).split('\n');
    expect(lines[0]).toBe(`curl -fL -o ${name} '${baseURL}/download/get/linux/x64/deb'`);
    expect(lines[1]).toBe(`echo '${entry.sha}  ${name}' | sha256sum -c`);
    expect(await page.content()).not.toContain(fileURL);
    await shot(page, 'download-linux-published');

    // What the copied command does: no page wanted, redirects followed, then the hash check.
    const first = await page.request.get('/download/get/linux/x64/deb', {
      maxRedirects: 0,
      headers: curl,
    });
    expect(first.status()).toBe(302);
    expect(first.headers()['location']).toBe(fileURL);
    const fetched = await page.request.get('/download/get/linux/x64/deb', { headers: curl });
    expect(fetched.status()).toBe(200);
    const body = await fetched.body();
    expect(body.length).toBe(Number(entry.size));
    expect(createHash('sha256').update(body).digest('hex')).toBe(shown);

    // Withdrawn: the same command fails (404) instead of saving a page; a browser goes to the card.
    await page.goto('/admin/console/downloads');
    await row.getByRole('switch').click();
    await expect(row).toContainText('未上架');
    await settle(page);
    const gone = await page.request.get('/download/get/linux/x64/deb', {
      maxRedirects: 0,
      headers: curl,
    });
    expect(gone.status()).toBe(404);
    const browser = await page.request.get('/download/get/linux/x64/deb', {
      maxRedirects: 0,
      headers: browserLike,
    });
    expect(browser.status()).toBe(302);
    expect(browser.headers()['location']).toBe('/download#linux');
    await page.goto('/download');
    await expect(card(page).getByTestId('download-missing')).toContainText(
      'Linux 版本暂未发布，请稍后再来。',
    );
  } finally {
    server.close();
    await rm(dir, { recursive: true, force: true });
  }
});

// The other specs expect the fixture's published Android build back, whatever happened above.
test.afterAll(async () => {
  await downloads('base');
});
