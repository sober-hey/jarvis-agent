// Differential driver: runs the ORIGINAL upstream TypeScript files so the
// Python port can be compared against them.  Node >= 24 with
// --experimental-transform-types is required (organ-guard.ts uses a
// constructor parameter property, which strip-only mode cannot handle).
//
// Usage: node --experimental-transform-types parity_driver.mjs cases.json
// Prints one JSON array, one result per input case, in the same order.

import { readFileSync } from 'node:fs'
import {
  OrganCircuitBreaker,
  assertWritableTarget,
  coreFingerprint,
  safeOrganFileName,
} from './organ-guard.ts'
import {
  explainCompileError,
  humanizeCompileError,
  needsTransform,
} from './organ-compiler.ts'

const cases = JSON.parse(readFileSync(process.argv[2], 'utf8'))
const results = []

function snapshot(breaker, name) {
  const record = breaker.peek(name)
  return {
    key: record.key,
    failures: record.failures,
    successes: record.successes,
    locked: record.locked,
    trips: record.trips,
    lastError: record.lastError ?? null,
  }
}

for (const item of cases) {
  switch (item.kind) {
    case 'explain':
      results.push({
        explain: explainCompileError(item.message),
        humanize: humanizeCompileError(item.message),
      })
      break
    case 'needs':
      results.push(needsTransform(item.source))
      break
    case 'target':
      results.push({ refusal: assertWritableTarget(item.target, item.root) })
      break
    case 'filename':
      results.push({ name: safeOrganFileName(item.name) })
      break
    case 'fingerprint':
      results.push({ digest: coreFingerprint(item.root, item.files) })
      break
    case 'breaker': {
      const breaker = new OrganCircuitBreaker(item.config ?? {}, item.lockFile)
      const steps = []
      for (const op of item.ops) {
        if (op.op === 'fail') {
          const verdict = breaker.recordFailure(op.name, op.error)
          steps.push({
            kind: 'fail',
            verdict,
            message: breaker.failureMessage(op.name, verdict, op.error),
            state: snapshot(breaker, op.name),
          })
        } else if (op.op === 'success') {
          const verdict = breaker.recordSuccess(op.name)
          steps.push({
            kind: 'success',
            verdict,
            state: snapshot(breaker, op.name),
          })
        } else if (op.op === 'unlock') {
          const unlocked = breaker.unlock(op.name)
          steps.push({
            kind: 'unlock',
            unlocked,
            state: snapshot(breaker, op.name),
          })
        } else {
          throw new Error(`unknown op ${op.op}`)
        }
      }
      const restored = new OrganCircuitBreaker(item.config ?? {}, item.lockFile)
      results.push({
        steps,
        restored: snapshot(restored, item.restoreName ?? item.ops[0].name),
      })
      break
    }
    default:
      throw new Error(`unknown case ${item.kind}`)
  }
}

process.stdout.write(JSON.stringify(results))
