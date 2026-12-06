import { Component, type ErrorInfo, type ReactNode } from 'react'

interface Props {
  children: ReactNode
}

interface State {
  error: Error | null
}

/** A render error in one page shows a message and a retry button there, instead of unmounting the whole app (a black screen). Give it a `key` that changes with the route so the next page starts clean. */
export class RouteErrorBoundary extends Component<Props, State> {
  state: State = { error: null }

  static getDerivedStateFromError(error: Error): State {
    return { error }
  }

  componentDidCatch(error: Error, info: ErrorInfo) {
    console.error('page failed to render', error, info.componentStack)
  }

  render() {
    if (!this.state.error) return this.props.children
    return (
      <div role="alert" className="mx-auto mt-16 max-w-xl rounded-2xl border border-rose-400/30 bg-rose-500/10 px-6 py-5 text-sm text-white/80">
        <strong className="block text-base text-white">This view failed to render</strong>
        <p className="mt-2 break-words text-white/60">{this.state.error.message}</p>
        <button
          type="button"
          className="mt-4 rounded-full border border-white/20 px-4 py-1.5 text-white hover:bg-white/10"
          onClick={() => this.setState({ error: null })}
        >
          Try again
        </button>
      </div>
    )
  }
}
