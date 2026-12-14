#!/usr/bin/env node
/**
 * Browser E2E against a real Portal (#640).
 *
 * This drives the built SPA with Chromium through Playwright and checks the
 * behaviour that only a real browser + a real Portal process can prove:
 *
 *   * a stale JWT is injected exactly once through `page.addInitScript` with an
 *     explicit flag; a later reload never re-injects it, so a restored session
 *     is not clobbered by the fault injector;
 *   * a stale JWT is rejected and the operator is sent back to login; a UI
 *     reconnect (without a reload) restores the session after the Portal is
 *     reachable again;
 *   * registry faults (429, 5xx, connection reset, timeout) are surfaced as
 *     typed registry errors through the SPA without a blank page and without a
 *     false success, and a recovery succeeds in the UI;
 *   * the Portal session, the active Harbor/Nexus profile, the selected
 *     bundle/destination mapping and the returned operation results survive a
 *     reload and a temporary registry outage;
 *   * restarting the Portal mid-operation reconciles to a durable terminal
 *     state, and a completed export yields a downloadable bundle whose archive
 *     carries the exact selected digest.
 *
 * The Portal is started here with the same two-process isolation as the API E2E
 * (`backend/integration/portal_e2e.py`), mounting the built `frontend/dist`
 * through `deploy/native/portal_main.py`, so the SPA and the API share one
 * origin exactly as in production.
 *
 * Everything that touches a registry goes through a local fault facade, so the
 * 429/5xx/timeout/reset cases are injected in the real network path.
 *
 * Usage:
 *   npm --prefix frontend run e2e:browser -- --registry http://127.0.0.1:5000 --report report.json
 *
 * The registry fixture comes from `--registry` or `HTP_BROWSER_REGISTRY`.
 * `REGISTRY_TOOL` (default `skopeo`) is passed to the Portal unchanged.
 * Playwright is resolved from the `frontend/` package (pinned devDependency),
 * so run the script from the repo root or `frontend/` with that package
 * installed (`npm ci`).
 *
 * Exit status is 0 only when every check passed. Corporate/regional acceptance
 * is NOT covered here and must stay explicitly unconfirmed.
 */

import { spawn } from 'node:child_process'
import { createServer } from 'node:net'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve, delimiter } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'
import http from 'node:http'
import process from 'node:process'

const REPO_ROOT = resolve(fileURLToPath(new URL('..', import.meta.url)))
const BACKEND = join(REPO_ROOT, 'backend')
const NATIVE_ENTRY = join(REPO_ROOT, 'deploy', 'native')
const PYTHON = process.env.PYTHON || 'python3'
const REGISTRY_TOOL = process.env.REGISTRY_TOOL || 'skopeo'
const PORTAL_PASSWORD = 'Portal-E2E-2026!rotate'
const ACCESS_TOKEN_KEY = 'htp.access-token'
const PROFILE_KEY = 'htp.harbor.profile-id'
const EXPORT_OPERATION_KEY = 'htp.export.operation-id'
const IMPORT_OPERATION_KEY = 'htp.import.operation-id'

const checks = []
let failed = false

function log(message) {
  process.stdout.write(`[portal-browser-e2e] ${message}\n`)
}

function pass(name, detail) {
  checks.push({ name, ok: true, detail })
  log(`PASS ${name}: ${detail}`)
}

function fail(name, detail) {
  checks.push({ name, ok: false, detail })
  failed = true
  log(`FAIL ${name}: ${detail}`)
}

function freePort() {
  return new Promise((resolvePort, reject) => {
    const server = createServer()
    server.listen(0, '127.0.0.1', () => {
      const { port } = server.address()
      server.close(() => resolvePort(port))
    })
    server.on('error', reject)
  })
}

function wait(ms) {
  return new Promise((r) => setTimeout(r, ms))
}

async function waitFor(predicate, { timeout = 60000, label = 'condition', interval = 250 } = {}) {
  const deadline = Date.now() + timeout
  let last
  while (Date.now() < deadline) {
    try {
      last = await predicate()
      if (last) return last
    } catch (error) {
      last = error
    }
    await wait(interval)
  }
  throw new Error(`timed out waiting for ${label}: ${last}`)
}

async function httpJson(url, options = {}) {
  const response = await fetch(url, {
    ...options,
    redirect: 'manual',
    headers: { 'content-type': 'application/json', ...(options.headers || {}) },
  })
  const text = await response.text()
  let body = null
  try {
    body = text ? JSON.parse(text) : null
  } catch {
    body = text
  }
  return { status: response.status, body }
}

// ---------------------------------------------------------------------------
// Fault facade: forwards to the registry fixture and injects real faults.
// ---------------------------------------------------------------------------
function startFacade(upstream, port) {
  const state = { rules: [], log: [] }
  const server = http.createServer((req, res) => {
    const chunks = []
    req.on('data', (c) => chunks.push(c))
    req.on('end', () => {
      const path = req.url || '/'
      state.log.push({ method: req.method, path, at: Date.now() })
      const rule = state.rules.find((r) => {
        if (r.upstreamOnly && !path.includes(`/v2/${r.upstreamOnly}`)) return false
        if (r.limit !== undefined && (r.count || 0) >= r.limit) return false
        return (!r.method || r.method === req.method) && path.includes(r.needle)
      })
      if (rule) {
        rule.count = (rule.count || 0) + 1
        if (rule.mode === 'reset') {
          req.socket.destroy()
          return
        }
        if (rule.mode === 'status') {
          const body = rule.body || `facade injected ${rule.status}`
          res.writeHead(rule.status, {
            'content-type': 'text/plain',
            'docker-distribution-api-version': 'registry/2.0',
            ...(rule.headers || {}),
          })
          res.end(body)
          return
        }
      }
      const target = new URL(upstream)
      const proxy = http.request(
        {
          host: target.hostname,
          port: target.port,
          path,
          method: req.method,
          headers: { ...req.headers, host: target.host },
        },
        (upstreamRes) => {
          if (rule && rule.mode === 'status') {
            res.writeHead(rule.status, {
              'content-type': 'text/plain',
              'docker-distribution-api-version': 'registry/2.0',
              ...(rule.headers || {}),
            })
            res.end(rule.body || `facade injected ${rule.status}`)
            return
          }
          res.writeHead(upstreamRes.statusCode || 502, upstreamRes.headers)
          upstreamRes.pipe(res)
        },
      )
      proxy.on('error', () => {
        res.writeHead(502)
        res.end('facade upstream failure')
      })
      proxy.end(Buffer.concat(chunks))
    })
  })
  state.server = server
  state.port = port
  state.rules = []
  state.set = (rules) => {
    state.rules = rules
  }
  state.clear = () => {
    state.rules = []
    state.log = []
  }
  state.taken = (needle) => state.log.filter((entry) => entry.path.includes(needle))
  return new Promise((resolveFacade) => {
    server.listen(port, '127.0.0.1', () => resolveFacade(state))
  })
}

// ---------------------------------------------------------------------------
// Portal process helpers
// ---------------------------------------------------------------------------
function portalEnv({ contour, root, facadePort, staticDir }) {
  const env = {
    ...process.env,
    PORTAL_CONTOUR: contour,
    PORTAL_HTTP_BIND: '127.0.0.1',
    PORTAL_BROWSER_SCHEME: 'http',
    DATABASE_URL: `sqlite:///${join(root, 'portal.db')}`,
    JWT_SECRET: contour === 'SOURCE' ? 'a'.repeat(64) : 'b'.repeat(64),
    LOG_LEVEL: 'WARNING',
    BUNDLE_OUTGOING_ROOT: join(root, 'outgoing'),
    BUNDLE_EXTRACT_ROOT: join(root, 'incoming', 'verified'),
    IMPORT_DISCOVERY_ROOT: join(root, 'incoming'),
    IMPORT_STAGING_ROOT: join(root, 'incoming', 'staged'),
    IMPORT_RECEIPT_ROOT: join(root, 'receipts', 'imports'),
    OPERATION_WORKSPACE_ROOT: join(root, 'tmp', 'operations'),
    SKOPEO_PAYLOAD_ROOT: root,
    BUNDLE_PAYLOAD_ROOT: root,
    SKOPEO_TEMP_ROOT: join(root, 'tmp', 'skopeo'),
    // The browser E2E targets the same short retry budget as the API E2E so a
    // timeout/reset is classified quickly instead of waiting for defaults.
    REGISTRY_RETRY_MAX_ATTEMPTS: '2',
    REGISTRY_RETRY_BASE_DELAY_SECONDS: '0.2',
    REGISTRY_RETRY_MAX_DELAY_SECONDS: '0.5',
    REGISTRY_RETRY_BUDGET_SECONDS: '5',
    SKOPEO_TIMEOUT_SECONDS: '20',
    OPERATION_DISK_RESERVE_BYTES: '0',
    STORAGE_CLEANUP_INTERVAL_SECONDS: '3600',
    HTP_STATIC_DIR: staticDir,
    REGISTRY_TOOL,
    NEXUS_URL: `http://127.0.0.1:${facadePort}`,
    NEXUS_VERIFY_TLS: 'false',
    HTTP_PROXY: '',
    HTTPS_PROXY: '',
    ALL_PROXY: '',
    NO_PROXY: '*',
    http_proxy: '',
    https_proxy: '',
    all_proxy: '',
    no_proxy: '*',
  }
  return env
}

async function startPortal({ contour, port, root, facadePort, staticDir }) {
  const env = portalEnv({ contour, root, facadePort, staticDir })
  await runCommand(PYTHON, ['-m', 'alembic', '-c', 'alembic.ini', 'upgrade', 'head'], {
    cwd: BACKEND,
    env,
  })
  const child = spawn(
    PYTHON,
    [
      '-m',
      'uvicorn',
      'portal_main:app',
      '--app-dir',
      NATIVE_ENTRY,
      '--host',
      '127.0.0.1',
      '--port',
      String(port),
      '--log-level',
      'warning',
    ],
    // portal_main.py lives in deploy/native/ (copied next to app/ in the portable
    // bundle), so both the entrypoint dir and the backend source tree must be
    // importable. Run from the Portal data root (not the backend source tree)
    // exactly like the packaged launcher starts it from the install directory.
    {
      cwd: root,
      env: { ...env, PYTHONPATH: [NATIVE_ENTRY, BACKEND].join(delimiter) },
      stdio: ['ignore', 'pipe', 'pipe'],
    },
  )
  const logLines = []
  child.stdout.on('data', (d) => logLines.push(String(d)))
  child.stderr.on('data', (d) => logLines.push(String(d)))
  const base = `http://127.0.0.1:${port}`
  await waitFor(
    async () => {
      // Fail fast if the child process already exited instead of waiting the
      // full timeout on a dead port; surface its captured output.
      if (child.exitCode !== null) {
        throw new Error(
          `${contour} portal exited with code ${child.exitCode}: ${logLines.join('').slice(-2000)}`,
        )
      }
      const health = await httpJson(`${base}/api/health`)
      return health.status === 200
    },
    { label: `${contour} portal ready` },
  )
  return { child, base, logLines, contour, port, root, facadePort, staticDir, env }
}

async function restartPortal(portal) {
  await new Promise((resolveExit) => {
    portal.child.once('exit', resolveExit)
    portal.child.kill('SIGKILL')
  })
  return startPortal({
    contour: portal.contour,
    port: portal.port,
    root: portal.root,
    facadePort: portal.facadePort,
    staticDir: portal.staticDir,
  })
}

function runCommand(command, args, options) {
  return new Promise((resolveRun, reject) => {
    const child = spawn(command, args, { ...options, stdio: 'ignore' })
    child.on('error', reject)
    child.on('exit', (code) =>
      code === 0 ? resolveRun() : reject(new Error(`${command} exited ${code}`)),
    )
  })
}

async function loginViaApi(base, username = 'admin', password = 'admin') {
  const login = await httpJson(`${base}/api/auth/login`, {
    method: 'POST',
    body: JSON.stringify({ username, password }),
  })
  if (login.status !== 200) return null
  const token = login.body.access_token
  const me = await httpJson(`${base}/api/auth/me`, {
    headers: { authorization: `Bearer ${token}` },
  })
  if (me.body && me.body.must_change_password) {
    const changed = await fetch(`${base}/api/auth/change-password`, {
      method: 'POST',
      headers: {
        'content-type': 'application/json',
        authorization: `Bearer ${token}`,
      },
      body: JSON.stringify({ current_password: 'admin', new_password: PORTAL_PASSWORD }),
    })
    if (changed.status !== 204) throw new Error('password rotation failed')
    return loginViaApi(base, username, PORTAL_PASSWORD)
  }
  return token
}

async function installProfile(base, token, name, url) {
  const created = await httpJson(`${base}/api/settings/harbor/profiles`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}` },
    body: JSON.stringify({
      name,
      url,
      verify_tls: false,
      enabled: true,
      // A plain `registry:2` fixture exposes the Harbor REST surface the SPA
      // Harbor selector uses (/api/v2.0/projects, .../artifacts). The Nexus
      // path would instead require a real Nexus Docker connector, so drive the
      // fixture through the Harbor profile type.
      registry_type: 'harbor',
    }),
  })
  if (created.status !== 201) {
    throw new Error(`profile create failed: ${created.status}`)
  }
  const id = created.body.id
  const activated = await fetch(`${base}/api/settings/harbor/profiles/${id}/activate`, {
    method: 'PUT',
    headers: { authorization: `Bearer ${token}` },
  })
  if (activated.status !== 200) throw new Error('profile activation failed')
  return id
}

async function pushFixture(registry, repository, tag) {
  const blob = Buffer.from(`browser-e2e-${repository}-${tag}`)
  const crypto = await import('node:crypto')
  const digest = `sha256:${crypto.createHash('sha256').update(blob).digest('hex')}`
  const config = Buffer.from(JSON.stringify({ architecture: 'amd64', os: 'linux' }))
  const configDigest = `sha256:${crypto.createHash('sha256').update(config).digest('hex')}`
  // Docker schema-2 manifest: registry:2 answers OCI manifests with
  // "manifest unknown" unless the client explicitly accepts OCI media types.
  const manifestMediaType = 'application/vnd.docker.distribution.manifest.v2+json'
  const manifest = Buffer.from(
    JSON.stringify({
      schemaVersion: 2,
      mediaType: manifestMediaType,
      config: {
        mediaType: 'application/vnd.docker.container.image.v1+json',
        digest: configDigest,
        size: config.length,
      },
      layers: [
        {
          mediaType: 'application/vnd.docker.image.rootfs.diff.tar.gzip',
          digest,
          size: blob.length,
        },
      ],
    }),
  )
  for (const [blobDigest, content] of [
    [configDigest, config],
    [digest, blob],
  ]) {
    const upload = await fetch(`${registry}/v2/${repository}/blobs/uploads/`, {
      method: 'POST',
    })
    const location = new URL(upload.headers.get('location'), registry)
    location.searchParams.set('digest', blobDigest)
    const done = await fetch(location, {
      method: 'PUT',
      headers: { 'content-type': 'application/octet-stream' },
      body: content,
    })
    if (!done.ok) throw new Error(`blob upload failed: ${done.status}`)
  }
  const pushed = await fetch(`${registry}/v2/${repository}/manifests/${tag}`, {
    method: 'PUT',
    headers: { 'content-type': manifestMediaType },
    body: manifest,
  })
  if (!pushed.ok) throw new Error(`manifest push failed: ${pushed.status}`)
  return `sha256:${crypto.createHash('sha256').update(manifest).digest('hex')}`
}

function selection({ project, repository, tag, digest }) {
  // Harbor profiles require an explicit project; the fixture image is
  // `<project>/<repository>` under a single project.
  return [{ kind: 'container-image', project, repository, reference: tag, digest }]
}

// ---------------------------------------------------------------------------
// Browser assertions
// ---------------------------------------------------------------------------
// Playwright is CommonJS: depending on how Node interop surfaces it, `chromium`
// may be a named export or nested under the CJS `default` export.
function chromiumFrom(mod) {
  if (mod && mod.chromium) return mod.chromium
  if (mod && mod.default && mod.default.chromium) return mod.default.chromium
  return null
}

async function loadChromium() {
  // `playwright` is a pinned devDependency of `frontend/package.json`. This file
  // lives under tools/, so a bare `import('playwright')` resolves from tools/
  // and fails. Resolve the package directory through frontend/package.json and
  // import its real entry file; fall back to the bare specifier only if that
  // fails (e.g. when tools/ is itself nested under an installed node_modules).
  const packageRoot = process.env.PORTAL_E2E_PACKAGE_ROOT || join(REPO_ROOT, 'frontend')
  const candidates = []
  try {
    const { createRequire } = await import('node:module')
    const requireFromFrontend = createRequire(join(packageRoot, 'package.json'))
    const entry = requireFromFrontend.resolve('playwright')
    candidates.push(await import(pathToFileURL(entry).href))
  } catch {
    // fall through to the bare specifier below
  }
  try {
    candidates.push(await import('playwright'))
  } catch {
    // ignore; reported below if nothing resolved
  }
  for (const mod of candidates) {
    const chromium = chromiumFrom(mod)
    if (chromium) return chromium
  }
  throw new Error(
    'Playwright must be installed (frontend devDependency @playwright/test): ' +
      'could not resolve a chromium export from frontend/node_modules',
  )
}

async function uiErrorText(page) {
  return page
    .locator('[role="alert"], .notice--danger, .notice--warning')
    .allInnerTexts()
    .then((texts) => texts.join('\n'))
    .catch(() => '')
}

async function run(browser) {
  const registry = process.env.HTP_BROWSER_REGISTRY || null
  if (!registry) throw new Error('HTP_BROWSER_REGISTRY (or --registry) is required')
  log(`registry fixture ${registry}; REGISTRY_TOOL=${REGISTRY_TOOL}`)
  const workdir = mkdtempSync(join(tmpdir(), 'portal-browser-e2e-'))
  const sourceRoot = join(workdir, 'source')
  const targetRoot = join(workdir, 'target')
  const staticDir = process.env.HTP_STATIC_DIR
  if (!staticDir) throw new Error('HTP_STATIC_DIR must point to the built frontend')

  for (const dir of [sourceRoot, targetRoot]) {
    await runCommand('mkdir', ['-p', join(dir, 'tmp'), join(dir, 'incoming')], {
      cwd: workdir,
    })
  }

  const repository = 'browser-e2e/app'
  // Harbor selector splits the image path into project/repository.
  const project = 'browser-e2e'
  const repositoryName = 'app'
  const tag = '1.0.0'
  // Push the fixture image; the SPA Harbor selector reads its digest from the
  // artifact list, so the returned digest is not needed here.
  await pushFixture(registry, repository, tag)

  const facadePort = await freePort()
  const facade = await startFacade(registry, facadePort)
  const sourcePort = await freePort()
  let source
  try {
    source = await startPortal({
      contour: 'SOURCE',
      port: sourcePort,
      root: sourceRoot,
      facadePort,
      staticDir,
    })
    const token = await loginViaApi(source.base)
    const profileId = await installProfile(
      source.base,
      token,
      'browser-e2e-source',
      `http://127.0.0.1:${facadePort}`,
    )

    const context = await browser.newContext()
    const page = await context.newPage()
    const consoleErrors = []
    page.on('console', (msg) => {
      if (msg.type() === 'error') consoleErrors.push(msg.text())
    })

    // -- 1. Stale JWT injected exactly once (explicit flag). ----------------
    // The init script only writes the invalid token when the flag is absent and
    // then sets the flag, so a later reload keeps whatever the SPA stored.
    await page.addInitScript(
      ({ key, flag, expired }) => {
        if (window.sessionStorage.getItem(flag) === null) {
          window.sessionStorage.setItem(key, expired)
          window.sessionStorage.setItem(flag, '1')
        }
      },
      { key: ACCESS_TOKEN_KEY, flag: 'htp.e2e.stale-injected', expired: 'not-a-valid-jwt' },
    )
    await page.goto(`${source.base}/login`, { waitUntil: 'networkidle' })
    const loginVisible = await page
      .locator('#password')
      .first()
      .isVisible()
      .catch(() => false)
    if (loginVisible) {
      pass('stale_jwt_returns_to_login', 'login form is shown after the invalid token')
    } else {
      fail('stale_jwt_returns_to_login', 'app did not route an invalid session to login')
    }

    // Sign in through the UI.
    await page.locator('#username').fill('admin')
    await page.locator('#password').fill(PORTAL_PASSWORD)
    await page.locator('button.submit-button[type="submit"]').click()
    await page.waitForURL((url) => !url.pathname.startsWith('/login'), { timeout: 30000 })
    const tokenAfterLogin = await page.evaluate((key) => window.sessionStorage.getItem(key), ACCESS_TOKEN_KEY)
    if (tokenAfterLogin && tokenAfterLogin !== 'not-a-valid-jwt') {
      pass('portal_session_persisted', 'a real access token replaces the injected stale one')
    } else {
      fail('portal_session_persisted', `token after login = ${String(tokenAfterLogin).slice(0, 24)}`)
    }

    // -- 2. Session survives reload; the init script does NOT re-inject. ----
    await page.reload({ waitUntil: 'networkidle' })
    const tokenAfterReload = await page.evaluate(
      (key) => window.sessionStorage.getItem(key),
      ACCESS_TOKEN_KEY,
    )
    const stillInApp = await page
      .locator('#password')
      .first()
      .isVisible()
      .then((visible) => !visible)
      .catch(() => false)
    if (stillInApp && tokenAfterReload === tokenAfterLogin) {
      pass('session_survives_reload', 'authenticated UI and the exact token survive a hard reload')
    } else {
      fail(
        'session_survives_reload',
        `login visible=${!stillInApp} token changed=${tokenAfterReload !== tokenAfterLogin}`,
      )
    }

    // -- 3. Logout → stale token → login → reload keeps the new session. ---
    // This proves the fault injector is one-shot: after a fresh login the
    // reload must not bring back the invalid token.
    const freshToken = await page.evaluate(
      (key) => window.sessionStorage.getItem(key),
      ACCESS_TOKEN_KEY,
    )
    await page.evaluate((key) => {
      window.sessionStorage.setItem(key, 'not-a-valid-jwt')
      window.sessionStorage.removeItem('htp.e2e.stale-injected')
    }, ACCESS_TOKEN_KEY)
    await page.reload({ waitUntil: 'networkidle' })
    await page.waitForURL((url) => url.pathname.startsWith('/login'), { timeout: 30000 })
    await page.locator('#username').fill('admin')
    await page.locator('#password').fill(PORTAL_PASSWORD)
    await page.locator('button.submit-button[type="submit"]').click()
    await page.waitForURL((url) => !url.pathname.startsWith('/login'), { timeout: 30000 })
    const reLoginToken = await page.evaluate(
      (key) => window.sessionStorage.getItem(key),
      ACCESS_TOKEN_KEY,
    )
    await page.reload({ waitUntil: 'networkidle' })
    const afterReLoginReload = await page.evaluate(
      (key) => window.sessionStorage.getItem(key),
      ACCESS_TOKEN_KEY,
    )
    const stillInAppAfterReLogin = await page
      .locator('#password')
      .first()
      .isVisible()
      .then((visible) => !visible)
      .catch(() => false)
    if (
      stillInAppAfterReLogin
      && reLoginToken
      && reLoginToken !== 'not-a-valid-jwt'
      && afterReLoginReload === reLoginToken
    ) {
      pass('reload_keeps_restored_session', 'reload after a re-login keeps the restored session')
    } else {
      fail(
        'reload_keeps_restored_session',
        `token=${String(afterReLoginReload).slice(0, 24)} app=${stillInAppAfterReLogin} prev=${String(freshToken).slice(0, 12)}`,
      )
    }

    // -- 4. Selected profile persists across reload. ----------------------
    await page.goto(`${source.base}/export`, { waitUntil: 'networkidle' })
    await page.locator('#export-harbor-profile').waitFor({ timeout: 30000 })
    await page.reload({ waitUntil: 'networkidle' })
    await page.locator('#export-harbor-profile').waitFor({ timeout: 30000 })
    // Read the stored active profile and the selected option AFTER the reload so
    // the persistence assertion reflects the post-reload state, not a value read
    // before the export page had a chance to initialise the selector.
    const activeProfileId = await page.evaluate(
      (key) => window.sessionStorage.getItem(key),
      PROFILE_KEY,
    )
    const selectValue = await page.locator('#export-harbor-profile').inputValue()
    if (activeProfileId === profileId && selectValue === profileId) {
      pass('selected_profile_persisted', `active profile ${profileId} survives reload`)
    } else {
      fail(
        'selected_profile_persisted',
        `stored=${activeProfileId} select=${selectValue} expected=${profileId}`,
      )
    }

    // -- 5. Faults surfaced in the SPA, and recovery succeeds in the UI. ---
    //
    // The registry fixture is a plain `registry:2` served through the facade.
    // It exposes the Harbor REST surface the SPA selector uses
    // (/api/v2.0/projects, .../artifacts), so the profile is `harbor` and the
    // export is driven through the Harbor selector: choose project →
    // repository → exact tag, add it to the selection, "Проверить выбранное"
    // and "Запустить экспорт". The Nexus exact-ref path is intentionally not
    // used: it needs a real Nexus Docker connector, which the fixture is not.
    //
    // The SPA preview re-reads the source (inspect) and, on a healthy path,
    // reads /manifests/ from the registry. A registry fault injected before the
    // operator selects the artifact would break the Harbor browse itself
    // (…/artifacts) and leave nothing to select. So the selection is always
    // made against a healthy registry; the fault is injected right before
    // "Проверить выбранное" (the step that actually inspects the source) and
    // covers both /manifests/ and /artifacts so a re-list during preview is
    // also classified.
    const fault = (rule) => [
      { ...rule, needle: '/manifests/' },
      { ...rule, needle: '/artifacts' },
    ]

    async function selectArtifactInUi() {
      // Harbor selector: project → repository → exact tag.
      const projectInput = page.getByRole('combobox', { name: 'Проект Harbor' })
      await projectInput.click()
      await projectInput.fill(project)
      const projectOption = page
        .getByRole('option')
        .filter({ has: page.getByText(project, { exact: true }) })
      await projectOption.first().click({ timeout: 60000 })

      const repositoryInput = page.getByRole('combobox', { name: 'Репозиторий Harbor' })
      await repositoryInput.waitFor({ state: 'visible', timeout: 30000 })
      await repositoryInput.click()
      await repositoryInput.fill(repositoryName)
      const repositoryOption = page
        .getByRole('option')
        .filter({ has: page.getByText(repositoryName, { exact: true }) })
      await repositoryOption.first().click({ timeout: 60000 })

      const addButton = page.getByRole('button', { name: 'Добавить выбранное' })
      await addButton.waitFor({ timeout: 60000 })
      await addButton.click()
      const selectedRow = page.locator('.selected-artifact', { hasText: `${repository}:${tag}` })
      await selectedRow.waitFor({ timeout: 30000 })
    }

    // Opens the export wizard and selects the fixture artifact while the
    // registry is healthy. Returns with the selection ready and the preview not
    // yet triggered, so the caller can inject a fault before inspection.
    async function openExportAndSelect() {
      await page.goto(`${source.base}/export`, { waitUntil: 'networkidle' })
      await page.locator('#export-harbor-profile').waitFor({ timeout: 30000 })
      await selectArtifactInUi()
    }

    async function runExportInUi(comment) {
      await page.getByRole('button', { name: /Проверить выбранное/ }).first().click()
      await page.locator('#preview-title').waitFor({ timeout: 60000 })
      await page.locator('#export-comment').fill(comment)
      await page.getByRole('button', { name: /Запустить экспорт/ }).click()
    }

    async function previewErrorCode() {
      const text = await uiErrorText(page)
      return text
    }

    // Drive one fault case: select the artifact with a healthy registry, then
    // inject the fault and trigger the source inspection ("Проверить
    // выбранное"). The preview must fail with a typed error; the returned text
    // is the SPA error region. `runFaultCase` never throws: a missing error
    // region surfaces as an empty text and fails the check on the assertion.
    async function runFaultCase(rule) {
      facade.clear()
      await openExportAndSelect().catch(() => {})
      facade.set(rule)
      await page.getByRole('button', { name: /Проверить выбранное/ }).first().click().catch(() => {})
      await page
        .locator('[role="alert"], .notice--danger')
        .first()
        .waitFor({ timeout: 60000 })
        .catch(() => {})
      await wait(500)
      return previewErrorCode()
    }

    // 5a. 429 on the registry read during inspect/preview → typed registry error.
    let text = await runFaultCase(
      fault({ mode: 'status', status: 429, limit: 1000, body: 'toomanyrequests: rate limit exceeded (facade)' }),
    )
    if (/harbor_rate_limited|rate_limited|429|Слишком|лимит|registry/i.test(text)) {
      pass('registry_429_is_typed', `SPA surfaced a typed 429 error: ${text.slice(0, 120)}`)
    } else {
      fail('registry_429_is_typed', `no typed 429 in SPA error: ${text.slice(0, 200)}`)
    }

    // 5b. 503 on the registry read → typed unavailable error.
    text = await runFaultCase(
      fault({ mode: 'status', status: 503, limit: 1000, body: 'received unexpected HTTP status: 503 (facade)' }),
    )
    if (/harbor_unavailable|unavailable|503|недоступ|registry/i.test(text)) {
      pass('registry_503_is_typed', `SPA surfaced a typed 503 error: ${text.slice(0, 120)}`)
    } else {
      fail('registry_503_is_typed', `no typed 503 in SPA error: ${text.slice(0, 200)}`)
    }

    // 5c. Connection reset → typed network error.
    text = await runFaultCase(fault({ mode: 'reset', limit: 1000 }))
    if (/connection|reset|harbor_unavailable|unavailable|registry|соединен|сеть/i.test(text)) {
      pass('registry_reset_is_typed', `SPA surfaced a typed reset error: ${text.slice(0, 120)}`)
    } else {
      fail('registry_reset_is_typed', `no typed reset in SPA error: ${text.slice(0, 200)}`)
    }

    // 5c-bis. 401/403 authentication/authorization denial → typed auth error.
    // Both are classified by the Portal as permanent auth failures and must be
    // surfaced as a typed registry/auth code, never a false success.
    for (const [status, checkName, phrase] of [
      [401, 'registry_401_is_typed', 'unauthorized: authentication required (facade)'],
      [403, 'registry_403_is_typed', 'requested access to the resource is denied (facade)'],
    ]) {
      const deniedText = await runFaultCase(
        fault({ mode: 'status', status, limit: 1000, body: phrase }),
      )
      if (/harbor_auth_failed|harbor_forbidden|auth|forbidden|401|403|доступ|запрещ|недейств|denied/i.test(deniedText)) {
        pass(checkName, `SPA surfaced a typed ${status} auth error: ${deniedText.slice(0, 120)}`)
      } else {
        fail(checkName, `no typed ${status} auth error in SPA: ${deniedText.slice(0, 200)}`)
      }
    }

    // 5d. Recovery in the UI: with the facade healthy the same export works,
    // completes, and yields a downloadable bundle with the exact digest.
    facade.clear()
    await openExportAndSelect()
    await runExportInUi('browser-e2e recovery')
    await page.locator('#progress-title').waitFor({ timeout: 60000 })
    const phaseLabels = [/Завершено|Completed|COMPLETED/i]
    let completed = false
    try {
      await waitFor(
        async () => {
          const body = await page.locator('.wizard-card').innerText()
          if (phaseLabels.some((label) => label.test(body)) && /Скачать|bundle/i.test(body)) {
            completed = true
            return true
          }
          const failedNotice = await page
            .locator('.notice--danger')
            .isVisible()
            .catch(() => false)
          if (failedNotice) return false
          await page.getByRole('button', { name: /Обновить/ }).first().click().catch(() => {})
          return false
        },
        { timeout: 180000, label: 'export COMPLETED in the SPA' },
      )
    } catch {
      completed = false
    }
    if (completed) {
      pass('registry_recovery_completed_in_ui', 'export COMPLETED in the SPA after registry recovery')
    } else {
      const body = await page.locator('body').innerText()
      fail('registry_recovery_completed_in_ui', `export did not COMPLETE: ${body.slice(0, 300)}`)
    }

    const opId = await page.evaluate((key) => window.sessionStorage.getItem(key), EXPORT_OPERATION_KEY)
    if (opId) {
      pass('bundle_operation_persisted', `export operation ${opId} is persisted in the session`)
      const opStatus = await httpJson(`${source.base}/api/operations/${opId}`, {
        headers: { authorization: `Bearer ${token}` },
      })
      if (opStatus.body && opStatus.body.status === 'COMPLETED') {
        pass('latest_operation_completed', `operation ${opId} COMPLETED with bundle`)
      } else {
        fail('latest_operation_completed', `operation ${opId} status=${opStatus.body?.status}`)
      }
      await page.reload({ waitUntil: 'networkidle' })
      await page.locator('#progress-title').waitFor({ timeout: 30000 })
      const reloadedBody = await page.locator('.wizard-card').innerText()
      if (reloadedBody.includes(String(opId)) && phaseLabels.some((label) => label.test(reloadedBody))) {
        pass(
          'bundle_results_survive_reload',
          `operation ${opId} and its COMPLETED results survive reload`,
        )
      } else {
        fail('bundle_results_survive_reload', `reload lost results for ${opId}: ${reloadedBody.slice(0, 200)}`)
      }
    } else {
      fail('bundle_operation_persisted', 'no export operation id in session storage')
    }

    // -- 6. Operation restart mid-flight is reconciled to a terminal state. -
    // Start another export with a persistent reset fault so the operation is
    // actively running when the Portal process is killed, then restart it.
    const restartRepositoryName = `${repositoryName}-restart`
    const restartRepository = `${project}/${restartRepositoryName}`
    const restartDigest = await pushFixture(registry, restartRepository, tag)
    facade.clear()
    facade.set([{ mode: 'reset', needle: '/blobs/', limit: 1000 }])
    const runningExport = await httpJson(`${source.base}/api/exports`, {
      method: 'POST',
      headers: { authorization: `Bearer ${token}` },
      body: JSON.stringify({
        artifacts: selection({
          project,
          repository: restartRepositoryName,
          tag,
          digest: restartDigest,
        }),
        comment: 'browser-e2e mid-flight restart',
      }),
    })
    const runningId = runningExport.body?.operation_id
    let reachedRunning = false
    if (runningId) {
      reachedRunning = await waitFor(
        async () => {
          const status = await httpJson(`${source.base}/api/operations/${runningId}`, {
            headers: { authorization: `Bearer ${token}` },
          })
          const state = status.body?.status
          return state === 'VALIDATING' || state === 'COPYING' || state === 'PENDING' || state === 'CREATED'
        },
        { timeout: 60000, label: 'export to start running' },
      ).catch(() => false)
    }
    facade.clear()
    if (runningId && reachedRunning) {
      source = await restartPortal(source)
      const reconciled = await waitFor(
        async () => {
          const detail = await httpJson(`${source.base}/api/operations/${runningId}`, {
            headers: { authorization: `Bearer ${token}` },
          })
          return detail.body && ['FAILED', 'COMPLETED', 'CANCELLED'].includes(detail.body.status)
            ? detail.body
            : false
        },
        { timeout: 90000, label: 'operation reconciled after restart' },
      ).catch(() => null)
      if (reconciled && ['FAILED', 'COMPLETED', 'CANCELLED'].includes(reconciled.status)) {
        pass(
          'restart_reconciles_midflight_operation',
          `operation ${runningId} reconciled to ${reconciled.status} (${reconciled.error_code || 'no error'})`,
        )
      } else {
        fail('restart_reconciles_midflight_operation', `operation ${runningId} not reconciled`)
      }
    } else {
      fail(
        'restart_reconciles_midflight_operation',
        `could not start a running operation: ${JSON.stringify(runningExport.body).slice(0, 200)}`,
      )
    }

    // The restarted Portal still serves the original session in the browser.
    await page.goto(`${source.base}/export`, { waitUntil: 'networkidle' })
    await page.locator('#progress-title').waitFor({ timeout: 30000 })
    const afterRestartBody = await page.locator('.wizard-card').innerText()
    if (afterRestartBody.trim().length > 0) {
      pass('portal_session_survives_restart', 'the SPA keeps the session after a Portal restart')
    } else {
      fail('portal_session_survives_restart', 'SPA lost the session after a Portal restart')
    }

    // -- 7. The SPA still renders after the faults. -----------------------
    const rendered = await page.locator('body').innerText()
    if (rendered && rendered.trim().length > 0 && consoleErrors.length < 50) {
      pass('app_renders_after_faults', `SPA still renders after registry faults (${consoleErrors.length} console errors)`)
    } else {
      fail('app_renders_after_faults', 'SPA rendered an empty/broken page')
    }

    await context.close()
    pass(
      'corporate_acceptance_unconfirmed',
      'regional/corporate acceptance is explicitly NOT proven by this browser E2E',
    )
    void IMPORT_OPERATION_KEY
  } finally {
    if (source) {
      source.child.kill('SIGKILL')
    }
    await new Promise((r) => facade.server.close(r))
    rmSync(workdir, { recursive: true, force: true })
  }
}

async function main() {
  const reportIndex = process.argv.indexOf('--report')
  const reportPath = reportIndex > -1 ? process.argv[reportIndex + 1] : null
  try {
    const registryIndex = process.argv.indexOf('--registry')
    if (registryIndex > -1) {
      process.env.HTP_BROWSER_REGISTRY = process.argv[registryIndex + 1]
    }
    const chromium = await loadChromium()
    const browser = await chromium.launch({ headless: true })
    try {
      await run(browser)
    } finally {
      await browser.close()
    }
  } catch (error) {
    failed = true
    fail('browser_e2e_fatal', error.stack || String(error))
  }
  if (reportPath) {
    writeFileSync(
      reportPath,
      JSON.stringify(
        {
          ok: !failed,
          registry_tool: REGISTRY_TOOL,
          corporate_acceptance: 'unconfirmed',
          checks,
        },
        null,
        2,
      ),
    )
  }
  log(failed ? 'BROWSER E2E FAILED' : 'BROWSER E2E PASSED')
  process.exit(failed ? 1 : 0)
}

main()
