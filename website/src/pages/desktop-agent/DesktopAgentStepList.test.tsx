/**
 * Where the opened island's reply starts: a finished one at its top, one that streams at
 * its newest line.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, screen } from '@testing-library/react'
import { renderWithProviders } from '../../test/helpers'
import { Reply } from './DesktopAgentStepList'
import type { DesktopAgentFeed } from './desktopAgentSteps'

const feed = (reply: string, streaming: boolean): DesktopAgentFeed => ({ steps: [], reply, streaming })
const box = () => screen.getByTestId('desktop-agent-reply')

/** jsdom lays nothing out: every element is 500 px tall. */
beforeEach(() => {
  vi.spyOn(Element.prototype, 'scrollHeight', 'get').mockReturnValue(500)
})
afterEach(() => { vi.restoreAllMocks() })

describe('the reply in the opened island', () => {
  it('opens at its top when it is finished, and stays there', () => {
    const view = renderWithProviders(<Reply feed={feed('9 sessions. Waiting for you: "A".', false)} slot="s" />)
    expect(box().scrollTop).toBe(0)
    view.rerender(<Reply feed={feed('9 sessions. Waiting for you: "A". More.', false)} slot="s" />)
    expect(box().scrollTop).toBe(0)
  })

  it('follows its newest line while it streams, also once it is done', () => {
    const view = renderWithProviders(<Reply feed={feed('9 sess', true)} slot="s" />)
    expect(box().scrollTop).toBe(500)
    box().scrollTop = 440
    view.rerender(<Reply feed={feed('9 sessions.', true)} slot="s" />)
    expect(box().scrollTop).toBe(500)
    box().scrollTop = 440
    view.rerender(<Reply feed={feed('9 sessions. Done.', false)} slot="s" />)
    expect(box().scrollTop).toBe(500)
  })

  it('stays where the person scrolled while it streams', () => {
    const view = renderWithProviders(<Reply feed={feed('9 sess', true)} slot="s" />)
    box().scrollTop = 100
    fireEvent.scroll(box())
    view.rerender(<Reply feed={feed('9 sessions.', true)} slot="s" />)
    expect(box().scrollTop).toBe(100)
  })

  it('follows a new reply that starts to stream in the open box', () => {
    const view = renderWithProviders(<Reply feed={feed('Looking.', false)} slot="s" />)
    expect(box().scrollTop).toBe(0)
    view.rerender(<Reply feed={feed('9 sess', true)} slot="s" />)
    expect(box().scrollTop).toBe(500)
    // From then on it is a box like any other: scrolled up, it stays.
    box().scrollTop = 100
    fireEvent.scroll(box())
    view.rerender(<Reply feed={feed('9 sessions.', true)} slot="s" />)
    expect(box().scrollTop).toBe(100)
  })
})
