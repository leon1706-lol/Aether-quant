import type { RuntimeState, Topology } from '../types/state'
import { useTopology } from '../api/hooks'
import { TopologyScene3D } from '../components/topology/TopologyScene3D'
import { ClusterList } from '../components/topology/ClusterList'
import { TopologyLearningPanel } from '../components/topology/TopologyLearningPanel'

export function TopologyPage({ state }: { state: RuntimeState | undefined }) {
  const { data: topology } = useTopology()
  // The API answers {} (not null) when the run wrote no topology, so ??  alone would hide state.topology; take the first source that has nodes.
  const hasNodes = (candidate: Topology | undefined) => (candidate?.nodes?.length ?? 0) > 0
  const resolvedTopology = [topology, state?.topology].find(hasNodes) ?? topology ?? state?.topology

  return (
    <div className="grid grid-cols-1 gap-4 lg:grid-cols-[1.6fr_1fr]">
      <TopologyScene3D topology={resolvedTopology} signals={state?.signals} />
      <div className="grid gap-4">
        <TopologyLearningPanel topology={resolvedTopology} />
        <ClusterList topology={resolvedTopology} />
      </div>
    </div>
  )
}
