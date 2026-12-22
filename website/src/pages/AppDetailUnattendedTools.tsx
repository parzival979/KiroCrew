/**
 * The app detail page's "Tools without asking" card: the tools the owner
 * approved for this App's Crew API turns to run unattended (`permissions.crewApi`
 * entries `turns.unattended:<tool>`), and those approved for work it gives its own Bots
 * (`turns.unattended.bots:<tool>`, `apps/crew_api_grant.py`), under a heading each, since
 * one tool can be approved for both. Read from the App row's `crewApiGrant`, so a tool an
 * update added that still waits for the owner is not here: the page's approval notice
 * offers it. Shown only for an installed App with at least one such tool.
 *
 * The Bots' part has a button that takes it back and leaves the rest of the App alone
 * (`ownBotsUnattendedRevoke` on the owner-only enable route). It stays taken back, listed
 * here and never in the notice, until the owner allows it again, which asks first and
 * then approves only those entries. On a disabled App that route would also switch the
 * App on, so there it can only be taken back. While the list of the App's Bots cannot be
 * read it cannot be allowed either, and can still be taken back. While the approval, or
 * what was taken back, cannot be read (`unknown`), the card says so, offers nothing to
 * approve, and keeps the take-back button of an App that may have such a part.
 *
 * The card states the approval and when it applies; it does not claim the tools are
 * running now. Whether a listed call runs unasked is decided on every call by the
 * gateway (`dashboard/crew_api_unattended.py`), from more than this page can see. While
 * the App is off, none does, and the card says so.
 */
import { useEffect, useId, useState } from 'react'
import { apiErrorCode } from '../api/apiError'
import { api } from '../api/client'
import { UNATTENDED_PREFIX, unattendedAction, unattendedTool } from '../components/appstore/crewApiScopes'
import { OWN_BOTS_PREFIX } from '../components/appstore/stagedGrants'
import AppDetailOwnBotNames, { ApprovalsUnreadable, OwnBotsUnreadableHint, confirmOwnBots } from './AppDetailOwnBotNames'
import ErrorNotice from '../components/ErrorNotice'
import { Btn, Card, CardTitle } from '../components/ui'
import { i18nT } from '../i18n/t'

/** The approved unattended entries among *approved*, in their order, each once. */
export function approvedUnattended(approved: unknown): string[] {
  if (!Array.isArray(approved)) return []
  const out: string[] = []
  for (const entry of approved) {
    if (typeof entry === 'string' && unattendedTool(entry) && !out.includes(entry)) out.push(entry)
  }
  return out
}

/** The gateway's code when it stored nothing. */
const NOT_SAVED = { takeBack: 'own_bots_not_saved', allow: 'agent_tools_not_saved' }

function ToolRows({ entries }: { entries: string[] }) {
  return (
    <ul className="mt-1 flex flex-col gap-1">
      {entries.map(unattendedTool).map(tool => (
        <li key={tool} className="flex flex-wrap items-baseline gap-x-2 gap-y-0.5 text-text">
          <span className="min-w-0 [overflow-wrap:anywhere]">{unattendedAction(tool)}</span>
          <code className="max-w-full break-all bg-bg-elevated border border-border px-1.5 py-0.5 rounded text-[11px] text-muted">{tool}</code>
        </li>
      ))}
    </ul>
  )
}

export default function AppDetailUnattendedTools({ appName, label, enabled, approved, revoked, unknown, declared, ownBots, onChanged }: {
  appName: string
  /** The App's name as the page shows it. */
  label: string
  enabled: boolean
  approved?: unknown
  /** The own Bots' entries the owner took back. */
  revoked?: unknown
  /** The approval, or what was taken back, could not be read. */
  unknown?: boolean
  /** The manifest's permissions: whether the App can have a Bots' part at all. */
  declared?: { crewApi?: unknown; members?: unknown }
  /** The Bots the App made (`AppDetailOwnBotNames`). */
  ownBots?: string[] | null
  onChanged?: () => void
}) {
  const [busy, setBusy] = useState(false)
  const [failed, setFailed] = useState<{ what: 'takeBack' | 'allow'; refused: boolean } | null>(null)
  const enableFirstId = useId()
  const unreadableId = useId()
  const entries = approvedUnattended(approved)
  const chats = entries.filter(e => e.startsWith(UNATTENDED_PREFIX))
  const bots = entries.filter(e => e.startsWith(OWN_BOTS_PREFIX))
  const takenBack = unknown ? [] : approvedUnattended(revoked).filter(e => e.startsWith(OWN_BOTS_PREFIX) && !bots.includes(e))
  // Nothing says there is a Bots' part to take back, nor that there is none.
  const mayHoldBots = !!unknown && bots.length === 0 && declared?.members === true && approvedUnattended(declared.crewApi).length > 0
  // A failed press says what the card still shows, so it goes once the card shows otherwise.
  const failureStands = failed?.what === 'takeBack' ? bots.length > 0 || mayHoldBots : !!failed && takenBack.length > 0
  useEffect(() => { if (failed && !failureStands) setFailed(null) }, [failed, failureStands])
  if (entries.length === 0 && takenBack.length === 0 && !unknown) return null
  const unreadable = ownBots === null

  const change = async (what: 'takeBack' | 'allow', send: () => Promise<unknown>) => {
    setBusy(true)
    setFailed(null)
    try {
      await send()
    } catch (e) {
      // The gateway's own word that nothing was stored, unlike an answer that was lost.
      setFailed({ what, refused: apiErrorCode(e) === NOT_SAVED[what] })
    } finally {
      // After a failure too: an answer that was lost may still have been stored.
      onChanged?.()
      setBusy(false)
    }
  }
  const allowAgain = async () => {
    const yes = await confirmOwnBots(takenBack, label)
    if (yes) await change('allow', () => api.enableApp(appName, false, { api: [], events: [], crewApi: takenBack }))
  }

  const chatsHeading = i18nT('pages.appDetailPage.unattended_chats')
  const botsHeading = i18nT('pages.appDetailPage.unattended_bots')
  const madeBots = <div className="mt-2"><AppDetailOwnBotNames names={ownBots} label={label} takenBack={bots.length === 0} /></div>
  const takeBack = (
    <Btn className="mt-2" disabled={busy} onClick={() => void change('takeBack', () => api.revokeOwnBotsUnattended(appName))}>
      {i18nT('pages.appDetailPage.own_bots_take_back')}
    </Btn>
  )
  const backHeading = i18nT('pages.appDetailPage.own_bots_ask_first')
  return (
    <Card data-testid="app-unattended-tools">
      <CardTitle>{i18nT('pages.appDetailPage.unattended_title')}</CardTitle>
      {!enabled && entries.length > 0 && <p className="mt-2 text-[13px] text-text">{i18nT('pages.appDetailPage.unattended_app_off')}</p>}
      <div className="mt-2 flex flex-col gap-3 text-[13px]" data-testid="app-unattended-tools-list">
        {unknown && <ApprovalsUnreadable label={label} />}
        {chats.length > 0 && (
          <section aria-label={chatsHeading}>
            <h4 className="font-medium text-text">{chatsHeading}</h4>
            <ToolRows entries={chats} />
          </section>
        )}
        {bots.length > 0 && (
          <section aria-label={botsHeading}>
            <h4 className="font-medium text-text">{botsHeading}</h4>
            <ToolRows entries={bots} />
            {madeBots}
            {takeBack}
          </section>
        )}
        {mayHoldBots && <div>{takeBack}</div>}
        {takenBack.length > 0 && (
          <section aria-label={backHeading}>
            <h4 className="font-medium text-text">{backHeading}</h4>
            <p className="mt-1 text-text" role="status">
              {i18nT('pages.appDetailPage.own_bots_taken_back', { name: label })}
              <span className="mt-1 block">{i18nT('pages.appDetailPage.own_bots_taken_back_chats', { name: label })}</span>
            </p>
            <ToolRows entries={takenBack} />
            {bots.length === 0 && !(enabled && unreadable) && madeBots}
            <Btn className="mt-2" disabled={busy || !enabled || unreadable} aria-describedby={!enabled ? enableFirstId : unreadable ? unreadableId : undefined} onClick={() => void allowAgain()}>
              {i18nT('pages.appDetailPage.own_bots_allow_again')}
            </Btn>
            {!enabled && <div id={enableFirstId} className="mt-1 text-[12px] text-muted">{i18nT('pages.appDetailPage.agent_tool_enable_app_first')}</div>}
            {enabled && unreadable && <div className="mt-1"><OwnBotsUnreadableHint id={unreadableId} /></div>}
          </section>
        )}
        {failureStands && (
          <ErrorNotice
            message={failed?.what === 'allow'
              ? i18nT(failed.refused ? 'pages.appDetailPage.own_bots_allow_failed' : 'pages.appDetailPage.own_bots_allow_unsure', { button: i18nT('pages.appDetailPage.own_bots_allow_again') })
              : i18nT(!failed?.refused ? 'pages.appDetailPage.own_bots_take_back_unsure' : unknown ? 'pages.appDetailPage.own_bots_not_taken_back' : 'pages.appDetailPage.own_bots_take_back_failed', { button: i18nT('pages.appDetailPage.own_bots_take_back') })}
            variant="inline"
            askAgent
          />
        )}
      </div>
      {enabled && entries.length > 0 && <p className="mt-3 text-[12px] text-muted">{i18nT('pages.appDetailPage.unattended_stop')}</p>}
    </Card>
  )
}
