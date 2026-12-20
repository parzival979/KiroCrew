/**
 * A Settings link to a consent switch drawn only in one point's panel opens that panel.
 * The card shows the first row's panel until another row is chosen, so without this a
 * search hit for such a switch lands on a panel that never draws it. The judge point's
 * two selects are covered in decisionsCard.test.tsx and the sub-agent task switch in
 * decisionsCard.deriveGate.test.tsx; the fixtures are in src/test/decisionsCardTestUtils.tsx.
 */
import { describe, it, expect, afterEach, vi } from 'vitest'
import { screen, cleanup, waitFor } from '@testing-library/react'

import { WATCHING_LOOP_SETTING_ID } from '../../components/commandPalette/settingsSearchCore'
import { renderSection, pointRow, PANEL_DRAWS, SCOPE_SWITCH, stubGateway } from '../../test/decisionsCardTestUtils'
// DecisionsCard loads these two panes with React.lazy; importing them here gives the
// first case a warm chunk instead of a cold load inside the wait.
import './DecisionsPointPanel'
import './DecisionsProviderPicker'

afterEach(() => {
  cleanup()
  vi.restoreAllMocks()
  localStorage.clear()
})

/** Registry id, the point row whose panel draws it, and the switch's accessible name. */
const PANEL_SWITCHES: Array<[string, string, string]> = [
  [
    'developer.also-send-the-conversation-and-tool-call-inputs-so-jev-can-score-compaction',
    'Which tool calls a compaction would keep',
    SCOPE_SWITCH.compaction,
  ],
  [
    'developer.also-send-snippets-of-recalled-memories-so-jev-can-drop-the-ones-that-do-not-help',
    'Which recalled memories reach the prompt',
    SCOPE_SWITCH.memory_text,
  ],
  [
    'developer.also-send-screenshots-of-the-agent-s-browser-tab',
    'Browser steps: pick and check',
    SCOPE_SWITCH.browser_images,
  ],
  [WATCHING_LOOP_SETTING_ID, 'Quiet check-ins: wake or skip', SCOPE_SWITCH.nudge_evidence],
]

describe('a Settings link to a consent switch in one point panel', () => {
  it.each(PANEL_SWITCHES)('%s opens %s', async (id, point, control) => {
    stubGateway({ enabled: true })
    renderSection(`/settings/developer/feature-previews?highlight=${encodeURIComponent(id)}`)
    expect(await screen.findByRole('switch', { name: control }, PANEL_DRAWS)).toBeInTheDocument()
    expect(pointRow(point).getAttribute('aria-selected')).toBe('true')
  })

  // The search withholds the result in this state (settingsSearchGovernance.test.ts). An old
  // link still opens the right panel.
  it.each(PANEL_SWITCHES)('%s opens %s without its switch while Decisions is off', async (id, point, control) => {
    stubGateway({ enabled: false })
    renderSection(`/settings/developer/feature-previews?highlight=${encodeURIComponent(id)}`)
    await waitFor(() => expect(pointRow(point).getAttribute('aria-selected')).toBe('true'), PANEL_DRAWS)
    await screen.findByRole('tabpanel', {}, PANEL_DRAWS)
    expect(screen.queryByRole('switch', { name: control })).toBeNull()
  })

  it.each(['auto', 'llm'])('finds the watching-loop switch by its id with the judge set to %s', async provider => {
    stubGateway({ enabled: true }, { decisions: { bucket: 100, nudge_wake: { provider } } })
    renderSection(`/settings/developer/feature-previews?highlight=${encodeURIComponent(WATCHING_LOOP_SETTING_ID)}`)
    const toggle = await screen.findByRole('switch', { name: SCOPE_SWITCH.nudge_evidence }, PANEL_DRAWS)
    expect(toggle.closest(`[data-setting-id="${WATCHING_LOOP_SETTING_ID}"]`)).not.toBeNull()
  })
})
