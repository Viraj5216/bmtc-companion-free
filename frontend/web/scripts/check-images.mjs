import { spawn } from 'node:child_process'
import { mkdir } from 'node:fs/promises'
import { setTimeout as delay } from 'node:timers/promises'
import { chromium } from 'playwright'

const port = 4173
const url = `http://127.0.0.1:${port}`
const output = new URL('../artifacts/', import.meta.url)
await mkdir(output, { recursive: true })
const server = spawn('npm', ['run', 'dev', '--', '--host', '127.0.0.1', '--port', String(port), '--strictPort', '--bypass-lock'], {
  stdio: ['ignore', 'pipe', 'pipe'],
  env: { ...process.env, BROWSER: 'none' },
})
let serverOutput = ''
server.stdout.on('data', (chunk) => { serverOutput += chunk.toString() })
server.stderr.on('data', (chunk) => { serverOutput += chunk.toString() })
let browser

try {
  let ready = false
  for (let attempt = 0; attempt < 80; attempt += 1) {
    if (server.exitCode !== null) throw new Error(`Vite exited before becoming ready: ${serverOutput}`)
    try {
      const response = await fetch(url)
      if (response.ok) { ready = true; break }
    } catch { /* server is still starting */ }
    await delay(250)
  }
  if (!ready) throw new Error(`Vite did not become ready: ${serverOutput}`)

  browser = await chromium.launch({ channel: 'chrome', headless: true })
  for (const width of [360, 768, 1280]) {
    const page = await browser.newPage({ viewport: { width, height: 900 }, deviceScaleFactor: 1 })
    const pageErrors = []
    page.on('pageerror', (error) => pageErrors.push(error.message))
    await page.goto(url, { waitUntil: 'networkidle', timeout: 30000 })
    await page.evaluate(() => document.fonts.ready)

    const fleetCards = page.locator('.fleet-card')
    if (await fleetCards.count() !== 4) throw new Error(`${width}px expected four fleet guide cards`)
    for (const image of await page.locator('.fleet-image img').all()) {
      await image.scrollIntoViewIfNeeded()
      await image.evaluate((node) => node.decode())
      const state = await image.evaluate((node) => {
        const frame = node.parentElement.getBoundingClientRect()
        const rendered = node.getBoundingClientRect()
        return { naturalWidth: node.naturalWidth, naturalHeight: node.naturalHeight, objectFit: getComputedStyle(node).objectFit, frameRatio: frame.width / frame.height, renderedRatio: rendered.width / rendered.height }
      })
      const sourceRatio = state.naturalWidth / state.naturalHeight
      if (state.naturalWidth < 1100 || state.objectFit !== 'contain' || Math.abs(state.frameRatio - 16 / 9) > 0.03 || Math.abs(state.renderedRatio - sourceRatio) > 0.03) throw new Error(`${width}px fleet image failed full-frame check: ${JSON.stringify(state)}`)
    }
    const sarigeCard = fleetCards.filter({ has: page.getByRole('heading', { name: 'Bengaluru Sarige' }) })
    await sarigeCard.getByRole('button', { name: 'BS6 · newer light blue and white' }).click()
    await page.waitForFunction(() => document.querySelector('.fleet-card img')?.getAttribute('src')?.endsWith('sarige-bs6.webp'))
    await sarigeCard.locator('img').evaluate((image) => image.decode())
    const astraCard = fleetCards.filter({ has: page.getByRole('heading', { name: 'Astra' }) })
    await astraCard.getByRole('button', { name: 'Tata Starbus EV · blue' }).click()
    await page.waitForFunction(() => Array.from(document.querySelectorAll('.fleet-card')).find((card) => card.querySelector('h3')?.textContent === 'Astra')?.querySelector('img')?.getAttribute('src')?.endsWith('astra-tata-starbus-ev.webp'))
    await astraCard.locator('img').evaluate((image) => image.decode())
    await page.getByRole('button', { name: 'ಕನ್ನಡ' }).click()
    if (!(await page.getByRole('heading', { name: 'ಬಿಎಂಟಿಸಿ ಬಸ್ ಮಾರ್ಗದರ್ಶಿ' }).isVisible())) throw new Error(`${width}px Kannada fleet heading did not render`)
    const kannadaSarige = page.locator('.fleet-card').filter({ has: page.getByRole('heading', { name: 'ಬೆಂಗಳೂರು ಸಾರಿಗೆ' }) })
    await kannadaSarige.getByRole('button', { name: 'BS6 · ಹೊಸ ತಿಳಿ ನೀಲಿ ಮತ್ತು ಬಿಳಿ' }).click()
    await kannadaSarige.locator('img').evaluate((image) => image.decode())
    await page.getByRole('button', { name: 'EN', exact: true }).click()
    await sarigeCard.getByRole('button', { name: 'BS4 · older dark blue and white' }).click()
    await astraCard.getByRole('button', { name: 'Ashok Leyland · violet and white' }).click()

    const hero = page.locator('img.hero-photo')
    await hero.scrollIntoViewIfNeeded()
    await hero.waitFor({ state: 'visible' })
    await hero.evaluate((image) => image.decode())
    const heroState = await hero.evaluate((image) => ({
      naturalWidth: image.naturalWidth,
      visible: image.getBoundingClientRect().width > 0 && getComputedStyle(image).visibility !== 'hidden' && Number(getComputedStyle(image).opacity) > 0,
      inViewport: (() => { const rect = image.getBoundingClientRect(); return rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth })(),
    }))

    const banner = page.locator('.majestic-banner > img')
    await banner.scrollIntoViewIfNeeded()
    await banner.waitFor({ state: 'visible' })
    await banner.evaluate((image) => image.decode())
    await page.waitForTimeout(550)
    const bannerState = await banner.evaluate((image) => ({
      naturalWidth: image.naturalWidth,
      visible: image.getBoundingClientRect().width > 0 && getComputedStyle(image).visibility !== 'hidden' && Number(getComputedStyle(image).opacity) > 0,
      inViewport: (() => { const rect = image.getBoundingClientRect(); return rect.bottom > 0 && rect.top < innerHeight && rect.right > 0 && rect.left < innerWidth })(),
    }))

    if (heroState.naturalWidth <= 0 || !heroState.visible || !heroState.inViewport) throw new Error(`${width}px hero image failed visibility check: ${JSON.stringify(heroState)}`)
    if (bannerState.naturalWidth <= 0 || !bannerState.visible || !bannerState.inViewport) throw new Error(`${width}px Majestic image failed visibility check: ${JSON.stringify(bannerState)}`)
    if (pageErrors.length) throw new Error(`${width}px browser errors: ${pageErrors.join('; ')}`)

    await page.evaluate(() => window.scrollTo(0, 0))
    await page.waitForTimeout(1250)
    await page.screenshot({ path: new URL(`fleet-${width}.png`, output).pathname, fullPage: true, animations: 'disabled' })
    console.log(`${width}px: hero naturalWidth=${heroState.naturalWidth}, visible; Majestic naturalWidth=${bannerState.naturalWidth}, visible; screenshot saved.`)
    await page.close()
  }
} finally {
  await browser?.close()
  server.kill('SIGTERM')
}
