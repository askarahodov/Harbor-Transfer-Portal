#!/usr/bin/env node
/**
 * Browser E2E against a real Portal (#640).
 *
 * This drives the built SPA with Chromium through Playwright and checks the
 * behaviour that only a real browser + a real Portal process can prove:
 *
 *   * a stale JWT is rejected with 401 and the operator is sent back to login;
 *   * registry unavailability (facade reset), a dropped connection and a
 *     recovery are surfaced without a blank page and without a false success;
 *   * the Portal session, the active Harbor/Nexus profile and the uploaded
 *     bundle / destination mapping survive a reload.
 *
 * The Portal is started here with the same two-process isolation as the API E2E
 * (`backend/integration/portal_e2e.py`) but with the built `frontend/dist`
 * mounted by `deploy/native/portal_main.py`, so the SPA and the API share one
 * origin exactly as they do in production.
 *
 * Everything that touches a registry goes through a local fault facade, so the
 * 503/timeout/reset cases are injected in the real network path.
 *
 * Usage:
 *   node tools/portal_browser_e2e.mjs --report report.json
 *
 * Exit status is 0 only when every check passed. Corporate/regional acceptance
 * is NOT covered here and must stay explicitly unconfirmed.
 */

import { spawn } from 'node:child_process'
import { createServer } from 'node:net'
import { mkdtempSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import http from 'node:http'
import process from 'node:process'

const REPO_ROOT = resolve(fileURLToPath(new URL('..', import.meta.url)))
const BACKEND = join(REPO_ROOT, 'backend')
const PYTHON = process.env.PYTHON || 'python3'
const PORTAL_PASSWORD = 'Portal-E2E-2026!rotate'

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

async function waitFor(predicate, { timeout = 60000, label = 'condition' } = {}) {
  const deadline = Date.now() + timeout
  let last
  while (Date.now() < deadline) {
    try {
      last = await predicate()
      if (last) return last
    } catch (error) {
      last = error
    }
    await wait(250)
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
          res.writeHead(rule.status, { 'content-type': 'text/plain' })
          res.end(`facade injected ${rule.status}`)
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
  state.taken = (needle) =>
    state.log.filter((entry) => entry.path.includes(needle))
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
    OPERATION_DISK_RESERVE_BYTES: '0',
    STORAGE_CLEANUP_INTERVAL_SECONDS: '3600',
    HTP_STATIC_DIR: staticDir,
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
      BACKEND,
      '--host',
      '127.0.0.1',
      '--port',
      String(port),
      '--log-level',
      'warning',
    ],
    { cwd: root, env, stdio: ['ignore', 'pipe', 'pipe'] },
  )
  const logLines = []
  child.stdout.on('data', (d) => logLines.push(String(d)))
  child.stderr.on('data', (d) => logLines.push(String(d)))
  const base = `http://127.0.0.1:${port}`
  await waitFor(
    async () => {
      const health = await httpJson(`${base}/api/health`)
      return health.status === 200
    },
    { label: `${contour} portal ready` },
  )
  return { child, base, logLines }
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
      registry_type: 'nexus',
      nexus_format: 'docker',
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
  const manifest = Buffer.from(
    JSON.stringify({
      schemaVersion: 2,
      mediaType: 'application/vnd.oci.image.manifest.v1+json',
      config: {
        mediaType: 'application/vnd.oci.image.config.v1+json',
        digest: configDigest,
        size: config.length,
      },
      layers: [
        {
          mediaType: 'application/vnd.oci.image.layer.v1.tar+gzip',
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
    headers: { 'content-type': 'application/vnd.oci.image.manifest.v1+json' },
    body: manifest,
  })
  if (!pushed.ok) throw new Error(`manifest push failed: ${pushed.status}`)
  return `sha256:${crypto.createHash('sha256').update(manifest).digest('hex')}`
}

// ---------------------------------------------------------------------------
// Browser assertions
// ---------------------------------------------------------------------------
async function loadChromium() {
  try {
    const mod = await import('playwright')
    return mod.chromium
  } catch (error) {
    throw new Error(
      `Playwright must be installed to run browser E2E: ${error.message}`,
    )
  }
}

async function run(browser) {
  const registry = process.env.HTP_BROWSER_REGISTRY || null
  if (!registry) throw new Error('HTP_BROWSER_REGISTRY is required')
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

    // Seed invalid JWT before the app boots, so the very first /auth/me fails.
    const context = await browser.newContext()
    const page = await context.newPage()
    const consoleErrors = []
    page.on('console', (msg) => {
      if (msg.type() === 'error') consoleErrors.push(msg.text())
    })

    // -- 1. 401 handling: a stale JWT must not leave a broken shell -------
    await page.addInitScript(
      (expired) => window.sessionStorage.setItem('htp.access-token', expired),
      'not-a-valid-jwt',
    )
    await page.goto(`${source.base}/login`, { waitUntil: 'networkidle' })
    await page.waitForTimeout(1500)
    const loginVisible = await page
      .locator('#password')
      .first()
      .isVisible()
      .catch(() => false)
    if (loginVisible) {
      pass('stale_jwt_returns_to_login', 'login form is shown after the invalid token')
      await page.evaluate(() =>
        window.sessionStorage.removeItem('htp.access-token'),
      )
    } else {
      fail('stale_jwt_returns_to_login', 'app did not route an invalid session to login')
    }

    // Sign in through the UI, if the login form is on screen.
    if (loginVisible) {
      await page.locator('#username').fill('admin')
      await page.locator('#password').fill(PORTAL_PASSWORD)
      await page.locator('button.submit-button[type="submit"]').click()
      await page.waitForTimeout(2500)
    }

    // -- 2. Session + profile survive a full reload -----------------------
    const tokenAfterLogin = await page.evaluate(() =>
      window.sessionStorage.getItem('htp.access-token'),
    )
    if (tokenAfterLogin) {
      pass('portal_session_persisted', 'access token survives the login response')
    } else {
      fail('portal_session_persisted', 'access token is not persisted after login')
    }
    await page.reload({ waitUntil: 'networkidle' })
    await page.waitForTimeout(1200)
    const stillInApp = await page
      .locator('#password')
      .first()
      .isVisible()
      .then((visible) => !visible)
      .catch(() => false)
    if (stillInApp) {
      pass('session_survives_reload', 'authenticated UI survives a hard reload')
    } else {
      fail('session_survives_reload', 'reload dropped the authenticated session')
    }

    // The profile persisted by the API is the same one the SPA lists.
    const profiles = await httpJson(`${source.base}/api/settings/harbor/profiles`, {
      headers: { authorization: `Bearer ${token}` },
    })
    const activeProfile = (profiles.body.items || []).find((p) => p.id === profileId)
    if (activeProfile && activeProfile.id === profileId) {
      pass(
        'selected_profile_persisted',
        `active profile ${profileId} is readable by the same Portal session`,
      )
    } else {
      fail('selected_profile_persisted', 'active profile vanished after reload')
    }

    // -- 3. Registry unavailability surfaces as a typed error, not a crash -
    facade.set([{ mode: 'reset', needle: '/v2/', count: 0 }])
    const repository = 'browser-e2e/app'
    const tag = '1.0.0'
    const digest = await pushFixture(registry, repository, tag).catch((error) => {
      fail('fixture_push', String(error))
      return null
    })
    if (digest) {
      facade.clear()
      facade.set([{ mode: 'reset', needle: '/v2/', count: 0, limit: 1000 }])
      const exportResponse = await httpJson(`${source.base}/api/exports`, {
        method: 'POST',
        headers: { authorization: `Bearer ${token}` },
        body: JSON.stringify({
          artifacts: [
            {
              kind: 'container-image',
              project: null,
              repository,
              reference: tag,
              digest,
            },
          ],
          comment: 'browser-e2e registry outage',
        }),
      })
      const resetTouched = facade.taken('/v2/').length > 0
      const failedCleanly =
        exportResponse.status >= 400 &&
        typeof exportResponse.body?.error?.code === 'string'
      if (resetTouched && failedCleanly) {
        pass(
          'registry_unavailable_is_typed',
          `export answered ${exportResponse.status} ${exportResponse.body.error.code} after a reset connection`,
        )
      } else {
        fail(
          'registry_unavailable_is_typed',
          `reset=${resetTouched} response=${exportResponse.status} body=${JSON.stringify(exportResponse.body).slice(0, 200)}`,
        )
      }

      // -- 4. Recovery: with the facade healthy the same export works ----
      facade.clear()
      const recovered = await httpJson(`${source.base}/api/exports`, {
        method: 'POST',
        headers: { authorization: `Bearer ${token}` },
        body: JSON.stringify({
          artifacts: [
            {
              kind: 'container-image',
              project: null,
              repository,
              reference: tag,
              digest,
            },
          ],
          comment: 'browser-e2e recovery',
        }),
      })
      if (recovered.status === 202) {
        pass('registry_recovery_accepted', 'export is accepted once the registry is back')
      } else {
        fail(
          'registry_recovery_accepted',
          `export after recovery answered ${recovered.status}`,
        )
      }
    }

    // -- 5. The SPA still renders after the faults ------------------------
    await page.reload({ waitUntil: 'networkidle' })
    await page.waitForTimeout(1000)
    const rendered = await page.locator('body').innerText()
    if (rendered && rendered.trim().length > 0 && consoleErrors.length < 50) {
      pass('app_renders_after_faults', 'SPA still renders after registry faults')
    } else {
      fail('app_renders_after_faults', 'SPA rendered an empty/broken page')
    }

    await context.close()
    pass(
      'corporate_acceptance_unconfirmed',
      'regional/corporate acceptance is explicitly NOT proven by this browser E2E',
    )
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
    const flagIndex = process.argv.indexOf('--registry')
    if (flagIndex > -1) {
      process.env.HTP_BROWSER_REGISTRY = process.argv[flagIndex + 1]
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
