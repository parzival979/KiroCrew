/**
 * Isolated capture entry for the approval receipt and the composer's notice
 * rows. In the app a receipt lasts 8 seconds after a decision, so this page
 * holds the real ApprovalReceipt still inside the composer's own glass pane,
 * over text, above a real ChatInput showing its plan hint row.
 */
import { createRoot } from 'react-dom/client'
import { Trans } from 'react-i18next'
import { Provider } from 'react-redux'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { MemoryRouter } from 'react-router-dom'

import ChatInput from '../src/components/ChatInput'
import { Glass } from '../src/components/Glass'
import { COMPOSER_NOTICE_GAP, COMPOSER_RADIUS } from '../src/components/composerRadius'
import { ReceiptCommand } from '../src/components/chat-input/commandFamily'
import { ApprovalReceipt } from '../src/components/chat-input/ToolApprovalCard'
import { initI18n } from '../src/i18n/all'
import { store } from '../src/store'
import '../src/index.css'

const COMMAND = 'find /workspace/project -maxdepth 4 -iname "*placeholder*" -not -path "*/node_modules/*" | head'
const noop = () => {}

document.documentElement.setAttribute('data-theme', new URLSearchParams(location.search).get('theme') || 'kiro-dark')
initI18n('en')
createRoot(document.getElementById('root')!).render(
  <Provider store={store}>
    <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
      <MemoryRouter>
        <div className="relative flex h-screen flex-col justify-end bg-bg pb-3 text-text">
          <p className="absolute inset-x-8 bottom-6 m-0 text-[15px] leading-6">{'Placeholder transcript text passing under the dock. '.repeat(40)}</p>
          <div className="relative mx-auto w-full max-w-[900px] px-4">
            <Glass radius={COMPOSER_RADIUS} className="glass-shadow" style={{ ['--composer-notice-radius' as string]: `${COMPOSER_RADIUS - COMPOSER_NOTICE_GAP}px` }}>
              <ApprovalReceipt kind="allowed_once" slot="capture" request="once">{null}</ApprovalReceipt>
              <ApprovalReceipt kind="granted" slot="capture" request="trust">
                <Trans i18nKey="components.chatInput.receipt_trusted_command_session" components={{ mono: <span><ReceiptCommand command={COMMAND} /></span> }} />
              </ApprovalReceipt>
            </Glass>
          </div>
          <div className="relative">
            <ChatInput value="Placeholder draft" onChange={noop} onSend={noop} connected prefillHint />
          </div>
        </div>
      </MemoryRouter>
    </QueryClientProvider>
  </Provider>,
)
