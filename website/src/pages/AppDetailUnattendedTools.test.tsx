/**
 * The "Tools without asking" card: hidden for an App with no approved
 * unattended tool (every App before `turns.unattended`), one plain line per approved
 * tool under the work it was approved for. A tool that still waits for the owner
 * is not shown, and the card states when the approval applies rather than claiming the
 * tools run now.
 */
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import type { ReactNode } from 'react'
import { MemoryRouter } from 'react-router-dom'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import AppDetailUnattendedTools, { approvedUnattended } from './AppDetailUnattendedTools'
import { unattendedAction } from '../components/appstore/crewApiScopes'
import { i18nT } from '../i18n/t'
import { confirmText, stubAppConfirm } from '../test/appConfirmStub'

const wrap = (children: ReactNode) => <MemoryRouter>{children}</MemoryRouter>
const APP = { appName: 'lens', label: 'Ledger Lens', enabled: true }
const CHATS = 'turns.unattended:fs_read'
const BOTS = 'turns.unattended.bots:fs_read'
const RUNS = "Runs without asking in its Bots' work"
const ASKS = 'Approval taken back'
const AGAIN = 'Approve its Bots again'
const BACK = 'You took back your approval for the tools below. It covered work that Ledger Lens gives its Bots. Calls that only read may still run without asking. Other calls ask you, unless your own settings allow them.'

describe('AppDetailUnattendedTools', () => {
  it('renders nothing for an App with no approved unattended tool', () => {
    for (const approved of [undefined, [], ['responses:write', 'bots:chat'], ['turns.unattended:'], 'turns.unattended:fs_read']) {
      const { container, unmount } = render(wrap(<AppDetailUnattendedTools {...APP} approved={approved} />))
      expect(container.textContent, JSON.stringify(approved)).toBe('')
      unmount()
    }
  })

  it('lists each approved tool once, in plain words, and no scope', () => {
    render(wrap(<AppDetailUnattendedTools {...APP} approved={['responses:write', 'turns.unattended:fs_read', 'turns.unattended:@tracker/list_issues', 'turns.unattended:fs_read']} />))
    const rows = screen.getByTestId('app-unattended-tools-list').querySelectorAll('li')
    expect(rows).toHaveLength(2)
    expect(rows[0].textContent).toBe(unattendedAction('fs_read') + 'fs_read')
    expect(rows[1].textContent).toBe(unattendedAction('@tracker/list_issues') + '@tracker/list_issues')
    expect(screen.getByText(i18nT('pages.appDetailPage.unattended_title'))).toBeTruthy()
    expect(screen.getByText('Tools run without asking only while this App and its Crew API access are on.')).toBeTruthy()
    const card = screen.getByTestId('app-unattended-tools')
    expect(card.querySelectorAll('p')).toHaveLength(1)
    expect(card.textContent).not.toContain('waits for you to approve')
    expect(card.textContent).not.toContain('Turn this App off')
  })

  it('lets long MCP tool descriptions shrink and wrap', () => {
    const tool = `@tracker/${'a'.repeat(128)}`
    render(wrap(<AppDetailUnattendedTools {...APP} approved={[`turns.unattended:${tool}`]} />))
    expect(screen.getByText(unattendedAction(tool))).toHaveClass('min-w-0', '[overflow-wrap:anywhere]')
  })

  it('groups the tools by the work they were approved for', () => {
    render(wrap(<AppDetailUnattendedTools {...APP} approved={['turns.unattended:fs_read', 'turns.unattended:grep', 'turns.unattended.bots:fs_read']} />))
    const tools = (name: string) => [...screen.getByRole('region', { name }).querySelectorAll('code')].map(c => c.textContent)
    expect(tools('Runs without asking in the chats it starts')).toEqual(['fs_read', 'grep'])
    expect(tools(RUNS)).toEqual(['fs_read'])
  })

  it('shows no heading for work with no approved tool', () => {
    render(wrap(<AppDetailUnattendedTools {...APP} approved={['turns.unattended.bots:grep']} />))
    expect(screen.getAllByRole('heading', { level: 4 }).map(h => h.textContent)).toEqual([RUNS])
  })

  it('reads only unattended entries', () => {
    expect(approvedUnattended(['turns.unattended:grep', 'github:run', 7, 'turns.unattended:grep'])).toEqual(['turns.unattended:grep'])
  })

  describe("taking the Bots' part back", () => {
    let posts: { path: string; body: unknown }[]
    let answer: () => Response

    beforeEach(() => {
      posts = []
      answer = () => new Response(JSON.stringify({ ok: true, name: 'lens' }), { status: 200, headers: { 'Content-Type': 'application/json' } })
      vi.stubGlobal('fetch', vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
        posts.push({ path: new URL(String(input), 'http://localhost').pathname, body: JSON.parse(String(init?.body ?? 'null')) })
        return answer()
      }))
    })
    afterEach(() => { vi.unstubAllGlobals() })

    const bots = () => screen.getByRole('region', { name: RUNS })
    const asks = () => screen.getByRole('region', { name: ASKS })

    it("has one button, in the Bots' group, that sends only the take-back", async () => {
      const changed = vi.fn()
      render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS, BOTS]} onChanged={changed} />))
      const button = screen.getByRole('button')
      expect(bots()).toContainElement(button)
      expect(button).toHaveTextContent('Make its Bots ask again')
      fireEvent.click(button)
      await waitFor(() => expect(changed).toHaveBeenCalled())
      expect(posts).toEqual([{ path: '/api/apps/lens/enable', body: { ownBotsUnattendedRevoke: true } }])
    })

    it('says a take-back that failed did not happen', async () => {
      answer = () => new Response(JSON.stringify({ error: 'the change was not saved; try again', code: 'own_bots_not_saved' }), { status: 500, headers: { 'Content-Type': 'application/json' } })
      const changed = vi.fn()
      render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS, BOTS]} onChanged={changed} />))
      fireEvent.click(screen.getByRole('button'))
      expect(await screen.findByText(/^Its Bots still have your approval to use these tools without asking\. Press “Make its Bots ask again” to try again\.$/)).toBeInTheDocument()
      // The page is read again: an answer that was lost may still have been stored.
      expect(changed).toHaveBeenCalledTimes(1)
      expect(screen.queryByText(/You took back|not saved/)).toBeNull()
      expect(screen.getByRole('button', { name: 'Make its Bots ask again' })).toBeEnabled()
    })

    const APP_WITH_BOTS = { ...APP, unknown: true, declared: { crewApi: ['turns.unattended:fs_read'], members: true } }

    it('keeps the failure and its button while the approval cannot be read, and claims no more', async () => {
      answer = () => new Response(JSON.stringify({ error: 'the change was not saved; try again', code: 'own_bots_not_saved' }), { status: 500, headers: { 'Content-Type': 'application/json' } })
      const { rerender } = render(wrap(<AppDetailUnattendedTools {...APP} approved={[BOTS]} />))
      fireEvent.click(screen.getByRole('button'))
      await screen.findByText(/still have your approval/)
      // The page is read again and the gateway cannot say what is approved.
      rerender(wrap(<AppDetailUnattendedTools {...APP_WITH_BOTS} approved={[]} revoked={[]} />))
      const unsure = 'This approval was not taken back. Press “Make its Bots ask again” to try again.'
      expect(screen.getByText(unsure)).toBeInTheDocument()
      expect(screen.queryByText(/still have your approval|You took back/)).toBeNull()
      fireEvent.click(screen.getByRole('button', { name: 'Make its Bots ask again' }))
      await waitFor(() => expect(posts).toHaveLength(2))
      expect(await screen.findByText(unsure)).toBeInTheDocument()
      // Read again: nothing is approved, so the failure no longer stands.
      rerender(wrap(<AppDetailUnattendedTools {...APP} approved={[]} revoked={[BOTS]} />))
      expect(screen.queryByText(unsure)).toBeNull()
      expect(asks()).toHaveTextContent(BACK)
    })

    it('claims nothing about a take-back whose answer was lost while the approval cannot be read', async () => {
      answer = () => new Response('', { status: 502 })
      render(wrap(<AppDetailUnattendedTools {...APP_WITH_BOTS} approved={[]} revoked={[]} />))
      fireEvent.click(screen.getByRole('button', { name: 'Make its Bots ask again' }))
      expect(await screen.findByText('Could not confirm that this approval was taken back. Press “Make its Bots ask again” to try again.')).toBeInTheDocument()
      expect(screen.queryByText(/was not taken back/)).toBeNull()
    })

    it('takes it back on the next press, once the gateway can read it', async () => {
      const read = answer
      answer = () => new Response(JSON.stringify({ error: 'the change was not saved; try again', code: 'own_bots_not_saved' }), { status: 500, headers: { 'Content-Type': 'application/json' } })
      const { rerender } = render(wrap(<AppDetailUnattendedTools {...APP_WITH_BOTS} approved={[]} revoked={[]} />))
      const press = () => fireEvent.click(screen.getByRole('button', { name: 'Make its Bots ask again' }))
      press()
      await screen.findByText(/^This approval was not taken back\./)
      answer = read
      press()
      await waitFor(() => expect(screen.queryByText(/was not taken back/)).toBeNull())
      expect(posts.map(p => p.body)).toEqual([{ ownBotsUnattendedRevoke: true }, { ownBotsUnattendedRevoke: true }])
      rerender(wrap(<AppDetailUnattendedTools {...APP} approved={[]} revoked={[BOTS]} />))
      expect(asks()).toHaveTextContent(BACK)
      expect(screen.queryByRole('alert')).toBeNull()
    })

    it.each([
      ['nothing taken back', [BOTS, 'turns.unattended.bots:grep'], [], ['fs_read', 'grep'], null],
      ['part taken back', [BOTS], ['turns.unattended.bots:grep'], ['fs_read'], ['grep']],
      ['all taken back', [], [BOTS, 'turns.unattended.bots:grep'], null, ['fs_read', 'grep']],
    ])('lists what is approved and what was taken back apart: %s', (_state, approved, revoked, runs, back) => {
      render(wrap(<AppDetailUnattendedTools {...APP} approved={approved} revoked={revoked} />))
      const listed = (name: string) => {
        const part = screen.queryByRole('region', { name })
        return part && [...part.querySelectorAll('code')].map(c => c.textContent)
      }
      expect(listed(RUNS)).toEqual(runs)
      expect(listed(ASKS)).toEqual(back)
      expect(screen.queryAllByText(/^You took back your approval/)).toHaveLength(back ? 1 : 0)
      // No heading or line says that a listed tool always asks.
      expect(screen.getByTestId('app-unattended-tools')).not.toHaveTextContent(/asks? you (first|before)|always ask/i)
    })

    it('offers nothing to approve while the approval cannot be read, also after a failed approval', async () => {
      stubAppConfirm(true)
      answer = () => new Response('', { status: 500 })
      const { rerender } = render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS]} revoked={[BOTS]} ownBots={['Scout']} />))
      fireEvent.click(screen.getByRole('button', { name: AGAIN }))
      await screen.findByText(/^Could not confirm that this approval was saved/)
      rerender(wrap(<AppDetailUnattendedTools {...APP_WITH_BOTS} approved={[]} revoked={[BOTS]} />))
      expect(screen.queryByRole('button', { name: AGAIN })).toBeNull()
      expect(screen.queryByText(/Could not confirm|You took back/)).toBeNull()
      expect(screen.getByRole('alert')).toHaveTextContent('Could not read what you approved for Ledger Lens. Open this page again in a moment.')
      expect(screen.getByRole('button', { name: 'Ask the agent' })).toBeInTheDocument()
    })

    it('has no take-back button for an App that can have no such part', () => {
      for (const declared of [undefined, { crewApi: ['turns.unattended:fs_read'] }, { crewApi: ['responses:write'], members: true }]) {
        const { unmount } = render(wrap(<AppDetailUnattendedTools {...APP} approved={[]} unknown declared={declared} />))
        expect(screen.getByRole('alert')).toHaveTextContent('Could not read what you approved')
        expect(screen.queryByRole('button', { name: 'Make its Bots ask again' })).toBeNull()
        unmount()
      }
    })

    it('drops the failure once the page shows the take-back was stored', async () => {
      answer = () => new Response('', { status: 502 })
      const { rerender } = render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS, BOTS]} />))
      fireEvent.click(screen.getByRole('button'))
      await screen.findByText(/^Could not confirm that this approval was taken back/)
      rerender(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS]} revoked={[BOTS]} />))
      expect(screen.queryByText(/^Could not confirm that this approval was taken back/)).toBeNull()
      rerender(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS, BOTS]} />))
      expect(screen.queryByText(/^Could not confirm that this approval was taken back/)).toBeNull()
    })

    it('shows what was taken back and asks before allowing only that again', async () => {
      const ask = stubAppConfirm(true)
      const changed = vi.fn()
      render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS]} revoked={[BOTS]} onChanged={changed} />))
      // Nothing on the card says this part is approved.
      expect(screen.getByText('Tools without asking')).toBeInTheDocument()
      expect(screen.queryByText(RUNS)).toBeNull()
      expect(asks()).toHaveTextContent(BACK + 'Chats Ledger Lens starts can still use these tools without asking you, whichever Bot answers.')
      expect(screen.queryByRole('button', { name: 'Make its Bots ask again' })).toBeNull()
      fireEvent.click(screen.getByRole('button', { name: AGAIN }))
      await waitFor(() => expect(changed).toHaveBeenCalled())
      expect(confirmText(ask.mock.calls[0][0])).toMatch(/^Let its Bots skip asking\s+These Bots will not ask you before they use the tools below\.\n• Read files on this computer\n\nTo take this back later, press “Make its Bots ask again” under “Tools without asking” on this page\. The rest of Ledger Lens stays as it is\.$/)
      const { grantsConsent } = posts[0].body as { grantsConsent: Record<string, string[]> }
      expect(Object.values(grantsConsent).flat()).toEqual([BOTS])
      expect(grantsConsent.crewApi).toEqual([BOTS])
    })

    it('lists a tool still taken back beside the approved ones', () => {
      const other = 'turns.unattended.bots:grep'
      render(wrap(<AppDetailUnattendedTools {...APP} approved={[BOTS]} revoked={[other]} />))
      expect(screen.getByRole('button', { name: 'Make its Bots ask again' })).toBeEnabled()
      expect(screen.getByRole('button', { name: AGAIN })).toBeEnabled()
      expect(asks()).toHaveTextContent('grep')
      expect(bots()).not.toHaveTextContent('grep')
    })

    it.each([
      ['the gateway stored nothing', 'agent_tools_not_saved', 'Its Bots still do not have your approval to use these tools without asking. Press “Approve its Bots again” to try again.'],
      ['the answer was lost', undefined, 'Could not confirm that this approval was saved. Press “Approve its Bots again” to try again.'],
    ])('says what a failed approval left when %s', async (_why, code, text) => {
      stubAppConfirm(true)
      answer = () => new Response(JSON.stringify({ error: 'the gateway is busy', code }), { status: 500, headers: { 'Content-Type': 'application/json' } })
      render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS]} revoked={[BOTS]} />))
      fireEvent.click(screen.getByRole('button'))
      expect(await screen.findByText(text)).toBeInTheDocument()
      expect(screen.queryByText(/still have your approval|busy/)).toBeNull()
    })

    it('a declined approval sends nothing', async () => {
      const ask = stubAppConfirm(false)
      render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS]} revoked={[BOTS]} />))
      fireEvent.click(screen.getByRole('button'))
      await waitFor(() => expect(ask).toHaveBeenCalled())
      expect(posts).toEqual([])
    })

    it('only takes back while the App is off', () => {
      const { unmount } = render(wrap(<AppDetailUnattendedTools {...APP} enabled={false} approved={[CHATS, BOTS]} />))
      expect(screen.getByRole('button', { name: 'Make its Bots ask again' })).toBeEnabled()
      unmount()
      render(wrap(<AppDetailUnattendedTools {...APP} enabled={false} approved={[CHATS]} revoked={[BOTS]} />))
      expect(screen.getByRole('button')).toBeDisabled()
      expect(screen.getByRole('button')).toHaveAccessibleDescription('Enable the app to turn these on.')
    })
  })

  it('says nothing is in effect while the App is off, and only then', () => {
    const off = 'This app is off, so none of this is in effect now.'
    const { rerender } = render(wrap(<AppDetailUnattendedTools {...APP} approved={[CHATS, BOTS]} />))
    expect(screen.queryByText(off)).toBeNull()
    expect(screen.getByText(/Tools run without asking only while/)).toBeInTheDocument()
    rerender(wrap(<AppDetailUnattendedTools {...APP} enabled={false} approved={[CHATS, BOTS]} />))
    expect(screen.getByText(off)).toBeInTheDocument()
    expect(screen.queryByText(/Tools run without asking only while/)).toBeNull()
  })

  describe('naming the Bots the App made', () => {
    const names = () => screen.getByTestId('own-bot-names')
    const card = (ownBots?: string[] | null, more: object = { approved: [CHATS, BOTS] }) => render(wrap(<AppDetailUnattendedTools {...APP} ownBots={ownBots} {...more} />))

    it('says whose Bots it covers, names them, then that later ones are covered too', () => {
      card(['Scout', 'Night Writer'])
      expect(names()).toHaveTextContent(/^Its Bots are the ones Ledger Lens created\. Bots you created are not among them\.\s*Scout\s*Night Writer\s*Any Bot Ledger Lens creates later is covered too\.$/)
      expect([...names().querySelectorAll('li')].map(li => li.textContent)).toEqual(['Scout', 'Night Writer'])
    })

    it('names them beside what was taken back, once', () => {
      card(['Scout'], { approved: [BOTS], revoked: ['turns.unattended.bots:grep'] })
      expect(screen.getAllByTestId('own-bot-names')).toHaveLength(1)
      card(['Scout'], { revoked: [BOTS] })
      expect(screen.getAllByTestId('own-bot-names')).toHaveLength(2)
    })

    it('names them, and says no Bot is covered, after all of it was taken back', () => {
      const only = 'Its Bots are the ones Ledger Lens created. Bots you created are not among them.'
      const { unmount } = card(['Scout'], { revoked: [BOTS] })
      expect(names().textContent).toBe(only + 'Scout')
      unmount()
      card([], { revoked: [BOTS] })
      expect(names().textContent).toBe(only)
    })

    it('folds the rest behind a button that says how many', () => {
      card(['A1', 'A2', 'A3', 'A4', 'A5', 'A6', 'A7'])
      expect(names()).not.toHaveTextContent('A6')
      const more = screen.getByRole('button', { name: '2 more' })
      expect(more).toHaveAttribute('aria-expanded', 'false')
      fireEvent.click(more)
      expect(names()).toHaveTextContent('A7')
      fireEvent.click(screen.getByRole('button', { name: 'Show less' }))
      expect(names()).not.toHaveTextContent('A6')
    })

    it('says it has made none, and that the first one is covered', () => {
      card([])
      expect(names()).toHaveTextContent(/^Its Bots are the ones Ledger Lens created\. Bots you created are not among them\.\s*It has not created any yet\. The first one it creates is covered, and so is every later one\.$/)
      card([], { revoked: [BOTS] })
      expect(screen.getByRole('button', { name: AGAIN })).toBeEnabled()
    })

    it('says they could not be read, never that there are none', () => {
      card(null)
      expect(names()).toHaveTextContent(/Could not read which Bots it has created so far\. An approval covers all of them, and any it creates later\./)
      expect(names()).not.toHaveTextContent('not created any')
      expect(within(names()).getByRole('alert')).toHaveTextContent('Could not read which Bots')
      expect(within(names()).getByRole('button', { name: 'Ask the agent' })).toBeInTheDocument()
      // Taking it back never waits for the list.
      expect(screen.getByRole('button', { name: 'Make its Bots ask again' })).toBeEnabled()
    })

    it('cannot be allowed while they could not be read, and says what to do', () => {
      const ask = stubAppConfirm(true)
      card(null, { revoked: [BOTS] })
      const allow = screen.getByRole('button', { name: AGAIN })
      expect(allow).toBeDisabled()
      expect(allow).toHaveAccessibleDescription('You can approve this once the list of its Bots can be read. If you edited config.json by hand, check it for mistakes. Then restart Kiro Crew and open this page again. Ask the agent')
      // One error for one cause: the line above does not promise what the button cannot do.
      expect(screen.queryByText(/^Could not read which Bots/)).toBeNull()
      fireEvent.click(allow)
      expect(ask).not.toHaveBeenCalled()
    })

    it('says nothing to a reader the gateway sent no names, or with no part for Bots', () => {
      card(undefined)
      expect(screen.queryByTestId('own-bot-names')).toBeNull()
      card(['Scout'], { approved: [CHATS] })
      expect(screen.queryByTestId('own-bot-names')).toBeNull()
    })

    it('shows a name as plain text and in full, a long word broken across lines', () => {
      const name = '<b>Your Bots</b> ' + 'x'.repeat(300)
      card([name])
      const chip = names().querySelector('li')!
      expect(chip.textContent).toBe(name)
      expect(chip.querySelector('b')).toBeNull()
      expect(chip).toHaveClass('max-w-full', '[overflow-wrap:anywhere]')
      expect(chip).not.toHaveClass('truncate')
    })

    it('names them on the card, not again in the question that allows it again', async () => {
      const ask = stubAppConfirm(false)
      card(['A1', 'A2', 'A3', 'A4', 'A5', 'A6'], { revoked: [BOTS] })
      expect(names()).toHaveTextContent(/A5\s*1 more$/)
      fireEvent.click(screen.getByRole('button', { name: AGAIN }))
      await waitFor(() => expect(ask).toHaveBeenCalled())
      expect(confirmText(ask.mock.calls[0][0])).toMatch(/^Let its Bots skip asking\s+These Bots will not ask you before they use the tools below\.\n• Read files on this computer\n\nTo take this back later/)
    })
  })
})
