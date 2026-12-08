import type { ClusterProfiles, ProfileInfo } from './types'

export function profileHeaderFor(override: string, detected?: string | null): string {
  return override.trim() || detected || 'EPP-Profile'
}

export function clusterProfileOptions(cluster: ClusterProfiles): ProfileInfo[] {
  const fallback = cluster.profiles.find((profile) => profile.name === cluster.default_profile)
  // The tool's "default" key is always the no-header option. Use the
  // discovered fallback's description when we can resolve it.
  const defaultOption: ProfileInfo = fallback
    ? { ...fallback, name: 'default' }
    : { name: 'default', source: 'cluster', scorers: [], pickers: [], filters: [] }
  const named = cluster.named_profiles_supported === false
    ? []
    : cluster.profiles.filter((profile) => profile.name !== 'default')
  return [...named, defaultOption]
}
