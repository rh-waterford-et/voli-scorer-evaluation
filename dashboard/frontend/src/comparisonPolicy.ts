import type { ProfileCheck, ScriptRun } from './types'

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

// --- coverage and winner eligibility ---------------------------------------

export interface RunCoverage {
  valid: number | null
  iterations: number | null
  samples: number | null
}

// Request coverage and the selected metric's sample count are distinct
// signals: a chunk-gap metric can have several samples from one request,
// and a metric can have no samples while every request succeeded (TPOT
// needs two timed text chunks). Null means the field is missing (older
// reports), which is reported as unavailable rather than zero.
export function runCoverageOf(run: ScriptRun, metric: string): RunCoverage {
  return {
    valid: run.validated_responses ?? run.valid_responses ?? null,
    iterations: run.iterations ?? null,
    samples: run.metrics?.[metric]?.n ?? null,
  }
}

// The per-cell sub-line: request coverage first, then the metric's sample
// count. "coverage unavailable" for older reports without request counts;
// the samples part is omitted when the metric summary carries no count.
export function coverageLabel(coverage: RunCoverage): string {
  const requests = coverage.valid != null && coverage.iterations != null
    ? `${coverage.valid}/${coverage.iterations} valid`
    : 'coverage unavailable'
  const samples = coverage.samples != null
    ? ` · ${coverage.samples} ${coverage.samples === 1 ? 'sample' : 'samples'}`
    : ''
  return `${requests}${samples}`
}

export interface CoverageEntry extends RunCoverage {
  profile: string
  label: string
}

// Advisory, never a block: incomplete request coverage, a metric with no
// samples at this load, and missing request counts are listed so a latency
// resting on few successful requests is visible. No thresholds.
export function coverageAdvisory(entries: CoverageEntry[], metricLabel: string): string | null {
  const notes: string[] = []
  for (const entry of entries) {
    const where = `${entry.profile} in ${entry.label}`
    if (entry.valid != null && entry.iterations != null && entry.valid < entry.iterations) {
      notes.push(`${where} validated ${entry.valid}/${entry.iterations} requests`)
    }
    if (entry.samples === 0) {
      notes.push(`${metricLabel} has no samples for ${entry.profile} (${entry.label})`)
    }
    if (entry.valid == null || entry.iterations == null) {
      notes.push(`request counts unavailable for ${where}`)
    }
  }
  if (!notes.length) return null
  return `Coverage at this load: ${notes.join('; ')}. Values may rest on few successful requests.`
}

// Winner highlighting needs competition: at least two distinct profiles
// with a value for the selected metric, statistic and load. The input is
// one representative value per profile (repeats already averaged), so two
// runs of the same profile count once.
export function countProfilesWithValue(values: Array<number | null>): number {
  return values.filter((value) => value != null).length
}
