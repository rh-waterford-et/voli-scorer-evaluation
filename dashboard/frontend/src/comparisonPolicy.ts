import type { ProfileCheck } from './types'

// Scorer warnings describe interpretation; only workload mismatches block a winner.
// A diagnostic check marks a scorer whose input signal provably cannot exist
// for this endpoint on current router builds. It is advisory like a warning —
// it never suppresses winner highlighting; the comparison view separates it
// so the banner can state that a latency difference cannot demonstrate that
// scorer's effect on this path.
export function comparisonState(
  mismatches: string[],
  profiles: string[],
  checks: Record<string, ProfileCheck> = {},
) {
  const warnings = new Map<string, ProfileCheck>()
  const diagnostics = new Map<string, ProfileCheck>()
  for (const profile of profiles) {
    const check = checks[profile]
    if (!check) continue
    if (check.severity === 'diagnostic') diagnostics.set(profile, check)
    else if (check.severity !== 'ok') warnings.set(profile, check)
  }
  return { comparable: mismatches.length === 0, warnings, diagnostics }
}
