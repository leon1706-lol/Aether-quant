import { fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { RouteErrorBoundary } from './RouteErrorBoundary'

let shouldThrow = true

function Broken() {
  if (shouldThrow) throw new Error('scene exploded')
  return <div>recovered</div>
}

describe('RouteErrorBoundary', () => {
  afterEach(() => {
    shouldThrow = true
    vi.restoreAllMocks()
  })

  it('renders its children when nothing fails', () => {
    render(
      <RouteErrorBoundary>
        <div>fine</div>
      </RouteErrorBoundary>,
    )
    expect(screen.getByText('fine')).toBeInTheDocument()
  })

  it('shows the error with a retry button instead of unmounting the app, and retries', () => {
    vi.spyOn(console, 'error').mockImplementation(() => {})
    render(
      <RouteErrorBoundary>
        <Broken />
      </RouteErrorBoundary>,
    )
    expect(screen.getByRole('alert')).toHaveTextContent('This view failed to render')
    expect(screen.getByText('scene exploded')).toBeInTheDocument()
    shouldThrow = false
    fireEvent.click(screen.getByRole('button', { name: 'Try again' }))
    expect(screen.getByText('recovered')).toBeInTheDocument()
  })
})
