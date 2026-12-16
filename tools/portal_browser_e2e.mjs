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
function startFacade(upstream, port, { harborRestFixture = false } = {}) {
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
        if (rule.mode === 'hang') {
          // Never answer: the transport blocks here, so the export stays in a
          // running state until the Portal is restarted mid-flight.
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
      // Test-only Harbor REST surface; the actual OCI reads/writes below
      // still reach registry:2. Never claim this is a live Harbor installation.
      if (harborRestFixture && req.method === 'GET') {
        const requested = new URL(path, 'http://fixture.invalid')
        const json = (body, extra = {}) => {
          res.writeHead(200, { 'content-type': 'application/json', ...extra })
          res.end(JSON.stringify(body))
        }
        if (requested.pathname === '/api/v2.0/systeminfo') {
          json({ harbor_version: 'fixture', auth_mode: 'db_auth' })
          return
        }
        if (requested.pathname === '/api/v2.0/projects') {
          json([{ project_id: 1, name: 'browser-target', public: false }], { 'x-total-count': '1' })
          return
        }
        if (requested.pathname === '/service/token') {
          const scope = requested.searchParams.get('scope') || ''
          const match = /^repository:(browser-target\/[^:]+):pull,push$/.exec(scope)
          if (!match) {
            res.writeHead(403)
            res.end()
            return
          }
          // Synthetic capability response for the test validator only, not a
          // registry login or valid production credential.
          const payload = Buffer.from(JSON.stringify({
            access: [{ type: 'repository', name: match[1], actions: ['pull', 'push'] }],
          })).toString('base64url')
          json({ token: 'fixture.' + payload + '.fixture' })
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
    // Keep a registry fault classified well within the SPA's 15s axios
    // timeout, so the preview returns a typed error instead of the browser
    // aborting the request and surfacing a generic request_failed.
    SKOPEO_TIMEOUT_SECONDS: '8',
    // regctl uses its own timeout setting; keep the same 8 s budget so the
    // timeout fault stays inside the browser request window on that transport.
    REGCTL_TIMEOUT_SECONDS: '8',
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

async function installProfile(base, token, name, url, registryType = 'nexus') {
  const created = await httpJson(`${base}/api/settings/harbor/profiles`, {
    method: 'POST',
    headers: { authorization: `Bearer ${token}` },
    body: JSON.stringify({
      name,
      url,
      verify_tls: false,
      enabled: true,
      // The fixture is a plain `registry:2`: it answers the Docker Registry v2
      // protocol (/v2/...) but not the Harbor REST surface (/api/v2.0/...).
      // The Nexus Docker profile drives the same v2 transport (skopeo) the API
      // E2E already proves, so the SPA inspects and exports through it.
      registry_type: registryType,
      ...(registryType === 'nexus' ? { nexus_format: 'docker' } : {}),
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
  // A Docker image config must be internally consistent: skopeo validates that
  // `rootfs.diff_ids` has one entry per manifest layer. `skopeo copy` streams
  // blobs and tolerates a minimal config, but `skopeo inspect` (the SPA exact
  // reference probe and the export preview) parses it and rejects a config
  // whose diff_ids do not match the layer count. Emit a complete config so
  // both transports succeed against the registry:2 fixture.
  const config = Buffer.from(
    JSON.stringify({
      architecture: 'amd64',
      os: 'linux',
      created: '2026-01-01T00:00:00Z',
      config: {},
      rootfs: { type: 'layers', diff_ids: [digest] },
      history: [{ created: '2026-01-01T00:00:00Z', created_by: 'browser-e2e fixture' }],
    }),
  )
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
  return {
    manifestDigest: `sha256:${crypto.createHash('sha256').update(manifest).digest('hex')}`,
    // The layer blob is fetched only during `skopeo copy`, whereas the config
    // blob is also read by `skopeo inspect`; exposing the layer digest lets a
    // test block just the copy without breaking inspection.
    layerDigest: digest,
  }
}

function selection({ repository, tag, digest }) {
  // Nexus Docker selection is the full Registry v2 image path, not a Harbor
  // project/repository pair, so `project` stays null.
  return [{ kind: 'container-image', project: null, repository, reference: tag, digest }]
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
  const tag = '1.0.0'
  await pushFixture(registry, repository, tag)

  const facadePort = await freePort()
  const facade = await startFacade(registry, facadePort)
  const sourcePort = await freePort()
  let source
  let target
  let targetFacade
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
    // Capture the export preview/inspect HTTP outcomes so a fault check can
    // report the real status and typed code the backend returned.
    const apiOutcomes = []
    const previewRequests = []
    page.on('request', (request) => {
      if (request.method() === 'POST' && new URL(request.url()).pathname === '/api/exports/preview') {
        previewRequests.push(request.postDataJSON())
      }
    })
    page.on('response', async (response) => {
      const url = response.url()
      if (!/\/api\//.test(url)) return
      if (response.request().method() !== 'POST') return
      let body = ''
      try {
        body = (await response.text()).slice(0, 400)
      } catch {
        body = '<unreadable>'
      }
      const ct = response.headers()['content-type'] || ''
      apiOutcomes.push({
        url: url.replace(/^https?:\/\/[^/]+/, ''),
        status: response.status(),
        ct,
        body,
      })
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
    // The fixture is a plain `registry:2` behind the facade: it speaks the
    // Docker Registry v2 protocol (the transport skopeo/`NexusService` uses and
    // the API E2E already proves) but not Harbor REST. The SPA therefore drives
    // a Nexus Docker profile through the exact-reference form: "Проверить
    // Docker image" inspects the tag (skopeo → typed error on a registry
    // fault), "Добавить образ в выбор" adds it, "Проверить выбранное" runs the
    // export preview and "Запустить экспорт" starts it.
    //
    // The inspect step reads /v2/<repo>/tags/list and /v2/<repo>/manifests/...
    // so the fault is injected on both. The selection is made against a healthy
    // registry, then the fault is injected before inspection so the operator
    // sees a typed registry error instead of a false success.
    const fault = (rule) => [
      { ...rule, needle: '/tags/list' },
      { ...rule, needle: '/manifests/' },
    ]

    async function openExportAndSelect() {
      await page.goto(`${source.base}/export`, { waitUntil: 'networkidle' })
      await page.locator('#export-harbor-profile').waitFor({ timeout: 30000 })
      const manual = page.locator('details.nexus-manual-fallback')
      if (await manual.isVisible().catch(() => false)) {
        const open = await manual.getAttribute('open')
        if (open === null) await manual.locator('summary').first().click()
      }
      const exactForm = page.locator('form.nexus-exact-form')
      await exactForm.locator('input[list="nexus-repositories"]').fill(repository)
      await exactForm.locator('input[list="nexus-tags"]').fill(tag)
      await exactForm.locator('button[type="submit"]').click()
      const addButton = page.getByRole('button', { name: 'Добавить образ в выбор' })
      await addButton.waitFor({ timeout: 60000 })
      await addButton.click()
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

    // Drive one fault case against the export preview. The artifact is selected
    // with a healthy registry (inspect + add succeed), then the fault is
    // injected and "Проверить выбранное" re-inspects the source through the
    // real transport (skopeo), which must surface a typed registry error.
    // `runFaultCase` never throws: a missing error region surfaces as an empty
    // text and fails the check on the assertion.
    async function runFaultCase(rule) {
      facade.clear()
      apiOutcomes.length = 0
      await openExportAndSelect()
      const before = {
        token: await page.evaluate((key) => window.sessionStorage.getItem(key), ACCESS_TOKEN_KEY),
        profile: await page.locator('#export-harbor-profile').inputValue(),
        selection: await page.locator('.selection-summary').innerText(),
      }
      const requestCount = previewRequests.length
      const previewButton = page.getByRole('button', { name: /Проверить выбранное/ }).first()
      const preState = await previewButton
        .evaluate((el) => ({
          disabled: el.disabled,
          summary: document.querySelector('.selection-summary')?.textContent?.trim() ?? '',
        }))
        .catch(() => ({ disabled: '?', summary: '?' }))
      facade.set(rule)
      await previewButton.click().catch(() => {})
      await page
        .locator('[role="alert"], .notice--danger')
        .first()
        .waitFor({ timeout: 60000 })
        .catch(() => {})
      await wait(500)
      const text = await previewErrorCode()
      const after = {
        token: await page.evaluate((key) => window.sessionStorage.getItem(key), ACCESS_TOKEN_KEY),
        profile: await page.locator('#export-harbor-profile').inputValue(),
        selection: await page.locator('.selection-summary').innerText(),
      }
      const sameState = Boolean(before.token)
        && before.token === after.token
        && before.profile === profileId && after.profile === profileId
        && before.selection === after.selection
        && !new URL(page.url()).pathname.startsWith('/login')
        && previewRequests.length > requestCount
      const checkName = 'registry_fault_preserves_session_and_selection_' + (rule[0].status ?? rule[0].mode)
      if (sameState) {
        pass(checkName, 'exact browser token, profile and selected artifact summary retained')
      } else {
        fail(checkName, 'registry fault changed session or selection, or no preview request occurred')
      }
      const outcomes =
        `previewDisabled=${preState.disabled} summary="${preState.summary}" :: ` +
        apiOutcomes.map((o) => `${o.status} [${o.ct}] ${o.url} ${o.body}`).join(' | ')
      return { text, outcomes }
    }

    // The Nexus/Skopeo transport classifies a registry fault into a typed
    // `nexus_*` (or `registry_*`/`skopeo_*`) code that the SPA renders as
    // "Код: <code>". Accept the code family that each fault maps to, plus the
    // operator-facing message, so the check proves a typed failure reached the
    // UI rather than a false success.
    const typedRegistry = /nexus_[a-z_]+|registry_[a-z_]+|skopeo_[a-z_]+|harbor_[a-z_]+/i

    // 5a. 429 on the registry read during preview → typed registry error.
    let result = await runFaultCase(
      fault({ mode: 'status', status: 429, limit: 1000, body: 'toomanyrequests: rate limit exceeded (facade)' }),
    )
    if (typedRegistry.test(result.text) || /429|rate|Слишком|лимит|истекло/i.test(result.text)) {
      pass('registry_429_is_typed', `SPA surfaced a typed 429 error: ${result.text.slice(0, 120)}`)
    } else {
      fail('registry_429_is_typed', `no typed 429 in SPA error: ${result.text.slice(0, 120)} | http: ${result.outcomes.slice(0, 400)}`)
    }

    // 5b. 503 on the registry read → typed unavailable error.
    result = await runFaultCase(
      fault({ mode: 'status', status: 503, limit: 1000, body: 'received unexpected HTTP status: 503 (facade)' }),
    )
    if (typedRegistry.test(result.text) || /503|недоступ|соединен|ошибк/i.test(result.text)) {
      pass('registry_503_is_typed', `SPA surfaced a typed 503 error: ${result.text.slice(0, 120)}`)
    } else {
      fail('registry_503_is_typed', `no typed 503 in SPA error: ${result.text.slice(0, 120)} | http: ${result.outcomes.slice(0, 400)}`)
    }

    // 5c. Connection reset → typed network error.
    result = await runFaultCase(fault({ mode: 'reset', limit: 1000 }))
    if (typedRegistry.test(result.text) || /connection|reset|недоступ|соединен|сеть|подключиться/i.test(result.text)) {
      pass('registry_reset_is_typed', `SPA surfaced a typed reset error: ${result.text.slice(0, 120)}`)
    } else {
      fail('registry_reset_is_typed', `no typed reset in SPA error: ${result.text.slice(0, 120)} | http: ${result.outcomes.slice(0, 400)}`)
    }

    // 5c-bis. 401/403 authentication/authorization denial → typed auth error.
    // Both are classified by the Portal as permanent auth failures and must be
    // surfaced as a typed registry/auth code, never a false success.
    for (const [status, checkName, phrase] of [
      [401, 'registry_401_is_typed', 'unauthorized: authentication required (facade)'],
      [403, 'registry_403_is_typed', 'requested access to the resource is denied (facade)'],
    ]) {
      // Real registries send a WWW-Authenticate challenge on 401: regctl
      // reports "empty challenge" without it, which hides the auth failure.
      const headers = status === 401
        ? { 'www-authenticate': `Basic realm="portal-e2e"` }
        : {}
      result = await runFaultCase(
        fault({ mode: 'status', status, limit: 1000, body: phrase, headers }),
      )
      if (/nexus_auth_failed|nexus_permission_denied|harbor_auth_failed|harbor_forbidden|auth|forbidden|401|403|доступ|запрещ|аутентификац|недейств|denied/i.test(result.text)) {
        pass(checkName, `SPA surfaced a typed ${status} auth error: ${result.text.slice(0, 120)}`)
      } else {
        fail(checkName, `no typed ${status} auth error in SPA: ${result.text.slice(0, 120)} | http: ${result.outcomes.slice(0, 400)}`)
      }
    }

    // 5d. Recovery in the UI: with the facade healthy the same export works,
    // completes, and yields a downloadable bundle with the exact digest. On
    // COMPLETED the wizard advances to step 4 ("Bundle готов к физическому
    // переносу") with the "Скачать bundle" action, so observe the whole export
    // page, not only the step-3 progress card.
    // Recover directly from the last fault on the existing wizard state:
    // no navigation, cache clearing, re-login or re-selecting artifacts.
    const failedPreview = previewRequests.at(-1)
    const previewCount = previewRequests.length
    const recoveryToken = await page.evaluate((key) => window.sessionStorage.getItem(key), ACCESS_TOKEN_KEY)
    facade.clear()
    await runExportInUi('browser-e2e recovery')
    const recoveredPreview = previewRequests.at(-1)
    const afterRecoveryToken = await page.evaluate((key) => window.sessionStorage.getItem(key), ACCESS_TOKEN_KEY)
    if (failedPreview && previewRequests.length > previewCount
      && JSON.stringify(recoveredPreview) === JSON.stringify(failedPreview)
      && recoveryToken && afterRecoveryToken === recoveryToken) {
      pass('registry_reconnect_same_preview_payload', 'retry reused the exact selection/profile payload and bearer')
    } else {
      fail('registry_reconnect_same_preview_payload', 'preview payload or session changed during recovery')
    }
    let completed = false
    try {
      await waitFor(
        async () => {
          const body = await page.locator('body').innerText()
          const readyVisible = await page
            .locator('#ready-title')
            .isVisible()
            .catch(() => false)
          if (readyVisible && /COMPLETED|Завершено/i.test(body) && /Скачать bundle/i.test(body)) {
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
      const readyAfterReload = await page
        .locator('#ready-title')
        .waitFor({ timeout: 30000 })
        .then(() => true)
        .catch(() => false)
      const reloadedBody = await page.locator('body').innerText()
      if (readyAfterReload && /COMPLETED|Завершено/i.test(reloadedBody) && /Скачать bundle/i.test(reloadedBody)) {
        pass(
          'bundle_results_survive_reload',
          `operation ${opId} and its COMPLETED bundle results survive reload`,
        )
      } else {
        fail('bundle_results_survive_reload', `reload lost results for ${opId}: ${reloadedBody.slice(0, 200)}`)
      }
    } else {
      fail('bundle_operation_persisted', 'no export operation id in session storage')
    }

    // -- 5e. Physical bundle handoff and TARGET recovery in a real browser. --
    // The operator harness is the only bridge between contours: download the
    // immutable SOURCE archive and then upload the two physical files to TARGET.
    if (!completed || !opId) throw new Error('SOURCE bundle required for TARGET recovery')
    const sourceHeaders = { authorization: `Bearer ${token}` }
    const meta = await httpJson(`${source.base}/api/exports/${opId}/bundle`, { headers: sourceHeaders })
    const ticket = await httpJson(`${source.base}/api/exports/${opId}/download-ticket`, {
      method: 'POST', headers: sourceHeaders,
    })
    if (meta.status !== 200 || ticket.status !== 200) throw new Error('bundle download metadata unavailable')
    const filename = meta.body.archive_name
    if (typeof filename !== 'string' || !/^[a-zA-Z0-9._-]+\.htp\.tar\.gz$/.test(filename)) {
      throw new Error('unexpected test bundle name')
    }
    const download = await fetch(new URL(ticket.body.download_url, source.base), { headers: sourceHeaders })
    if (!download.ok) throw new Error('SOURCE bundle download failed')
    const archive = Buffer.from(await download.arrayBuffer())
    const { createHash } = await import('node:crypto')
    const bundleDigest = createHash('sha256').update(archive).digest('hex')
    if (bundleDigest !== meta.body.sha256) throw new Error('physical bundle checksum mismatch')

    targetFacade = await startFacade(registry, await freePort(), { harborRestFixture: true })
    target = await startPortal({
      contour: 'TARGET', port: await freePort(), root: targetRoot,
      facadePort: targetFacade.port, staticDir,
    })
    const targetToken = await loginViaApi(target.base)
    if (!targetToken) throw new Error('TARGET fixture login failed')
    const targetProfile = await installProfile(
      target.base, targetToken, 'browser-e2e-target-harbor',
      `http://127.0.0.1:${targetFacade.port}`, 'harbor',
    )

    // Exercise HarborClient's real HTTP boundary, not a mocked Portal reply.
    // These are synthetic Harbor REST responses, not a running Harbor server.
    const targetHeaders = { authorization: `Bearer ${targetToken}` }
    const connectionUrl = `${target.base}/api/harbor/connection?profile_id=${targetProfile}`
    for (const [status, portalStatus, code] of [
      [401, 502, 'harbor_auth_failed'],
      [403, 502, 'harbor_forbidden'],
      [429, 503, 'harbor_rate_limited'],
      [503, 503, 'harbor_unavailable'],
    ]) {
      targetFacade.clear()
      targetFacade.set([{ mode: 'status', status, needle: '/api/v2.0/systeminfo', limit: 100 }])
      const error = await httpJson(connectionUrl, { headers: targetHeaders })
      const me = await httpJson(`${target.base}/api/auth/me`, { headers: targetHeaders })
      const name = `harbor_rest_${status}_preserves_portal_bearer`
      if (targetFacade.taken('/api/v2.0/systeminfo').length > 0
        && error.status === portalStatus && error.body?.error?.code === code && me.status === 200) {
        pass(name, 'real HTTP Harbor fault mapped to registry error; original Portal bearer still valid')
      } else {
        fail(name, `HTTP ${error.status}, code=${error.body?.error?.code}, auth/me=${me.status}`)
      }
    }
    targetFacade.clear()
    const connection = await httpJson(connectionUrl, { headers: targetHeaders })
    if (connection.status !== 200 || !connection.body?.connected) throw new Error('Harbor REST fixture did not recover')

    const targetContext = await browser.newContext()
    try {
      const targetPage = await targetContext.newPage()
      const uploadRequests = []
      const planRequests = []
      targetPage.on('request', (request) => {
        const pathname = new URL(request.url()).pathname
        if (request.method() === 'POST' && pathname === '/api/imports/upload') uploadRequests.push(pathname)
        if (request.method() === 'PUT' && /^\/api\/imports\/\d+\/destination-plan$/.test(pathname)) {
          planRequests.push({ pathname, body: request.postDataJSON() })
        }
      })
      await targetPage.goto(`${target.base}/login`, { waitUntil: 'networkidle' })
      await targetPage.locator('#username').fill('admin')
      await targetPage.locator('#password').fill(PORTAL_PASSWORD)
      await targetPage.locator('button.submit-button[type="submit"]').click()
      await targetPage.waitForURL((url) => !url.pathname.startsWith('/login'), { timeout: 30000 })
      await targetPage.goto(`${target.base}/import`, { waitUntil: 'networkidle' })
      const profile = targetPage.locator('#import-harbor-profile')
      await profile.waitFor({ timeout: 30000 })
      await profile.selectOption(targetProfile)
      await targetPage.locator('input[type="file"][multiple]').setInputFiles([
        { name: filename, mimeType: 'application/gzip', buffer: archive },
        { name: filename + '.sha256', mimeType: 'text/plain', buffer: Buffer.from(`${bundleDigest}  ${filename}\n`) },
      ])
      await targetPage.locator('#preview-title').waitFor({ timeout: 120000 })
      const mapping = targetPage.getByLabel('Container images → TARGET project', { exact: false })
      await mapping.locator('option[value="browser-target"]').waitFor({ state: 'attached', timeout: 30000 })
      await mapping.selectOption('browser-target')
      const snapshot = async () => ({
        token: await targetPage.evaluate((key) => window.sessionStorage.getItem(key), ACCESS_TOKEN_KEY),
        operation: await targetPage.evaluate((key) => window.sessionStorage.getItem(key), IMPORT_OPERATION_KEY),
        profile: await profile.inputValue(),
        mapping: await mapping.inputValue(),
        digest: await targetPage.locator('dd[title="' + bundleDigest + '"]').getAttribute('title'),
      })
      const before = await snapshot()
      if (!before.token || !before.operation || before.profile !== targetProfile
        || before.mapping !== 'browser-target' || before.digest !== bundleDigest || uploadRequests.length !== 1) {
        throw new Error('initial TARGET intake/plan state invalid')
      }
      const planPath = `/api/imports/${before.operation}/destination-plan`
      const validate = async () => {
        const response = targetPage.waitForResponse((response) =>
          new URL(response.url()).pathname === planPath && response.request().method() === 'PUT',
          { timeout: 60000 })
        await targetPage.getByRole('button', { name: 'Проверить TARGET', exact: true }).click()
        const result = await response
        return { status: result.status(), body: await result.json() }
      }
      for (const status of [401, 503]) {
        targetFacade.clear()
        targetFacade.set([{ mode: 'status', status, needle: '/api/v2.0/projects', limit: 100 }])
        const rejected = await validate()
        const after = await snapshot()
        const denied = rejected.status === 200 ? rejected.body?.valid === false : rejected.status >= 400 && rejected.status !== 401
        if (denied && targetFacade.taken('/api/v2.0/projects').length > 0
          && JSON.stringify(after) === JSON.stringify(before)
          && uploadRequests.length === 1 && !new URL(targetPage.url()).pathname.startsWith('/login')) {
          pass(`target_browser_harbor_${status}_retains_intake`, 'same bearer, profile, mapping, operation and bundle digest retained')
        } else {
          fail(`target_browser_harbor_${status}_retains_intake`, 'fault did not block plan or changed retained state')
        }
      }
      targetFacade.clear()
      const recovered = await validate()
      const after = await snapshot()
      if (recovered.status === 200 && recovered.body?.valid === true
        && JSON.stringify(after) === JSON.stringify(before)
        && uploadRequests.length === 1 && planRequests.length === 3
        && planRequests.every((request) => request.pathname === planPath
          && JSON.stringify(request.body) === JSON.stringify(planRequests[0].body))) {
        pass('target_browser_reconnect_same_bundle_and_mapping', 'exact plan replay succeeded without upload, re-login or navigation')
      } else {
        fail('target_browser_reconnect_same_bundle_and_mapping', 'TARGET recovery did not retain the exact plan/intake')
      }
    } finally {
      await targetContext.close()
    }

    // -- 6. Operation restart mid-flight is reconciled to a terminal state. -
    // Start another export and hang the blob reads so its copy blocks and the
    // operation is actively running (COPYING) when the Portal is killed, then
    // restart it. The manifest inspect is left healthy so the operation starts.
    const restartRepository = `${repository}-restart`
    const { manifestDigest: restartDigest, layerDigest: restartLayerDigest } =
      await pushFixture(registry, restartRepository, tag)
    facade.clear()
    // Block only the layer blob so `skopeo inspect` (which reads the config
    // blob) succeeds and the operation starts, then stalls in COPYING until the
    // Portal is killed mid-flight.
    facade.set([{ mode: 'hang', needle: `/blobs/${restartLayerDigest}`, limit: 1000 }])
    const runningExport = await httpJson(`${source.base}/api/exports`, {
      method: 'POST',
      headers: { authorization: `Bearer ${token}` },
      body: JSON.stringify({
        artifacts: selection({ repository: restartRepository, tag, digest: restartDigest }),
        comment: 'browser-e2e mid-flight restart',
      }),
    })
    const runningId = runningExport.body?.operation_id
    let reachedRunning = false
    const seenStates = []
    if (runningId) {
      reachedRunning = await waitFor(
        async () => {
          const status = await httpJson(`${source.base}/api/operations/${runningId}`, {
            headers: { authorization: `Bearer ${token}` },
          })
          const state = status.body?.status
          if (state && seenStates[seenStates.length - 1] !== state) seenStates.push(state)
          return ['CREATED', 'PENDING', 'VALIDATING', 'RUNNING', 'COPYING'].includes(state)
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
        `could not start a running operation: start=${JSON.stringify(runningExport.body).slice(0, 160)} states=${seenStates.join('>') || 'none'}`,
      )
    }

    // The restarted Portal still serves the original session in the browser.
    // The SPA restores the last operation, which may be the step-3 progress
    // view (#progress-title) or the step-4 ready card (#ready-title); accept
    // either instead of assuming a specific step.
    await page.goto(`${source.base}/export`, { waitUntil: 'networkidle' })
    await page
      .locator('#progress-title, #ready-title')
      .first()
      .waitFor({ timeout: 30000 })
    const afterRestartBody = await page.locator('body').innerText()
    if (afterRestartBody.trim().length > 0 && /Завершено|COMPLETED|Выполнено|Delivery/i.test(afterRestartBody)) {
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
    if (target) {
      target.child.kill('SIGKILL')
    }
    if (targetFacade) {
      await new Promise((r) => targetFacade.server.close(r))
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
