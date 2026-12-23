/**
 * Capture entry: a new chat's start screen with the `first_run_cards` preview
 * on. Mounts the REAL WelcomeView; Crew serves no suggestions, so the three
 * first-run cards show. Every `/api/*` read is answered locally.
 *
 * - ?scene=more   "Show more ideas" pressed: three more cards below.
 * - ?scene=phone  the same page in a 390px-wide frame.
 * - ?scene=offline  the gateway is disconnected: the cards are off.
 * - ?scene=failed  the suggestions request fails: three cards under the error line.
 * - ?scene=crew    Crew serves three suggestions, and "Show more ideas" is pressed.
 * - ?scene=settings  the preview's own row in Settings > Developer > Feature Previews.
 * ?theme=dark|light
 */
import { createRoot } from 'react-dom/client'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { Provider } from 'react-redux'
import { MemoryRouter } from 'react-router-dom'

import { initI18n } from '../src/i18n/all'
import { store } from '../src/store'
import { ThemeProvider } from '../src/hooks/useTheme'
import { api } from '../src/api/client'
import WelcomeView from '../src/components/WelcomeView'
import { FeaturePreviewsSection } from '../src/pages/settings/FeaturePreviewsSection'
import { i18nT } from '../src/i18n/t'
import { PREVIEW_FIRST_RUN_CARDS } from '../src/utils/previewFlags'
import '../src/index.css'

const params = new URLSearchParams(location.search)
const theme = params.get('theme') === 'light' ? 'light' : 'dark'
localStorage.setItem('mc-theme', theme)
localStorage.setItem('mc-color-theme', 'kiro')
localStorage.setItem(PREVIEW_FIRST_RUN_CARDS, '1')
document.documentElement.setAttribute('data-theme', theme === 'light' ? 'kiro-light' : 'kiro-dark')

const realFetch = globalThis.fetch.bind(globalThis)
globalThis.fetch = ((input: RequestInfo | URL, init?: RequestInit) => {
  const url = typeof input === 'string' ? input : input instanceof URL ? input.href : input.url
  if (new URL(url, location.href).pathname.startsWith('/api/')) {
    return Promise.resolve(new Response('{}', { status: 200, headers: { 'content-type': 'application/json' } }))
  }
  return realFetch(input, init)
}) as typeof globalThis.fetch
const scene = params.get('scene')
Object.assign(api, { suggestions: async () => {
  if (scene === 'failed') throw new Error('capture: suggestions down')
  const suggestions = scene === 'crew' ? ['Review my open pull requests', 'Plan this week\'s release', 'Find flaky tests in my repo'] : []
  return { suggestions, generated_at: 1, stale: false }
} })

await initI18n()

createRoot(document.getElementById('root')!).render(
  <Provider store={store}><MemoryRouter><QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <ThemeProvider>
      {scene === 'phone' ? (
        // A frame has its own viewport, so the page inside lays out at phone width.
        // Sized by style: a class named only under capture/ is not in the built CSS.
        <iframe title="phone" src={`first-run-cards.html?theme=${theme}`} style={{ width: 390, height: 760 }} className="block mx-auto border border-border" />
      ) : scene === 'settings' ? (
        // The width mirrors the Settings content column.
        <div className="bg-bg text-text" style={{ minHeight: '100vh', padding: 32 }}>
          <div style={{ maxWidth: 760 }}><FeaturePreviewsSection /></div>
        </div>
      ) : (
        <div className="h-screen bg-bg text-text flex flex-col px-4" data-capture-root>
          <WelcomeView setInput={() => {}} onSend={scene === 'offline' ? undefined : () => {}} chatKey="capture" />
        </div>
      )}
    </ThemeProvider>
  </QueryClientProvider></MemoryRouter></Provider>,
)

if (scene === 'settings') {
  // The capture root is the group box that holds the preview's row.
  const label = i18nT('pages.developer.featurePreviewsTab.first_run_cards')
  const ready = () => {
    const row = [...document.querySelectorAll('[data-setting-label]')].find(r => r.getAttribute('data-setting-label') === label)
    const box = row?.closest('[data-settings-card]')
    if (box) box.setAttribute('data-capture-root', '')
    else requestAnimationFrame(ready)
  }
  ready()
}
if (scene === 'more' || scene === 'crew') {
  const press = () => {
    const button = document.querySelector<HTMLButtonElement>('[data-testid="show-more-ideas"]')
    if (button) button.click()
    else requestAnimationFrame(press)
  }
  press()
}
if (scene === 'phone') {
  // The frame is the capture root only once the page inside has drawn its cards.
  const ready = () => {
    const frame = document.querySelector('iframe')
    // While the cards wait for the suggestions they sit in an aria-hidden, invisible block.
    const card = frame?.contentDocument?.querySelector('[data-kind]')
    if (frame && card && !card.closest('[aria-hidden]')) frame.setAttribute('data-capture-root', '')
    else requestAnimationFrame(ready)
  }
  ready()
}
