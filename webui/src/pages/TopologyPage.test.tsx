import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import type { RuntimeState, Topology } from '../types/state'
import { TopologyPage } from './TopologyPage'

const hook = vi.hoisted(() => ({ data: undefined as unknown }))
vi.mock('../api/hooks', () => ({ useTopology: () => ({ data: hook.data }) }))
vi.mock('../components/topology/TopologyScene3D', () => ({
  TopologyScene3D: ({ topology }: { topology?: Topology }) => <div>scene nodes: {topology?.nodes?.length ?? 'none'}</div>,
}))

const node = { symbol: 'AAA', cluster_id: 'c0', x: 1, y: 1, z: 1 }
const filled = { nodes: [node], links: [], clusters: [] } as unknown as Topology
const state = (topology: unknown) => ({ topology }) as unknown as RuntimeState

describe('TopologyPage', () => {
  it('takes state.topology when the API answers an empty object', () => {
    hook.data = {}
    render(<TopologyPage state={state(filled)} />)
    expect(screen.getByText('scene nodes: 1')).toBeInTheDocument()
  })

  it('prefers the API topology when it has nodes', () => {
    hook.data = filled
    render(<TopologyPage state={state({})} />)
    expect(screen.getByText('scene nodes: 1')).toBeInTheDocument()
  })

  it('renders without crashing when both are empty', () => {
    hook.data = {}
    render(<TopologyPage state={state({})} />)
    expect(screen.getByText('scene nodes: none')).toBeInTheDocument()
  })
})
