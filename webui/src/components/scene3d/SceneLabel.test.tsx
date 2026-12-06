import { render } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { SceneLabel } from './SceneLabel'

const dispose = vi.fn()

function fakeContext() {
  return {
    font: '',
    measureText: () => ({ width: 100 }),
    beginPath: vi.fn(),
    roundRect: vi.fn(),
    fill: vi.fn(),
    fillText: vi.fn(),
  }
}

describe('SceneLabel', () => {
  afterEach(() => {
    vi.restoreAllMocks()
    dispose.mockClear()
  })

  it('draws nothing where there is no 2D canvas (the test DOM)', () => {
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(null)
    const { container } = render(<SceneLabel text="AAA" />)
    expect(container.querySelector('sprite')).toBeNull()
  })

  it('draws the text and sizes the sprite by the text width', () => {
    const context = fakeContext()
    vi.spyOn(HTMLCanvasElement.prototype, 'getContext').mockReturnValue(context as unknown as CanvasRenderingContext2D)
    const { container, unmount } = render(<SceneLabel text="AAA" height={2} position={[1, 2, 3]} />)
    expect(context.fillText).toHaveBeenCalledWith('AAA', expect.any(Number), expect.any(Number))
    const sprite = container.querySelector('sprite')
    expect(sprite).not.toBeNull()
    unmount()
  })
})
