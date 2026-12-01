#!/usr/bin/env node
/**
 * 对拍用的"答案端"：直接跑 vendor/ 里那份**上游 TypeScript 源码**，一个字符都不重写。
 *
 * 为什么需要它：python 对译的正确性不能靠"我看着像"，只能靠同一批输入两边各跑一遍。
 * 上游 ``index.ts`` 是一个 7000 行的 DSH 插件，裸 import 会拉进 @deepseek-ai/* 依赖；
 * 因此这里按**行号切出纯函数区段**，逐段写成临时 .ts 再 import——切的是原文，
 * 没有改写、没有补实现，切片区间登记在 vendor/digital-life-core/UPSTREAM.json。
 *
 * 协议：stdin 一个 JSON 数组 ``[{op, args}, ...]``，stdout 一个 JSON 数组
 * ``[{ok:true, result}, {ok:false, error}, ...]``，按输入顺序一一对应。
 *
 * 运行环境要求 node >= 22.18（原生 TypeScript 类型擦除）。
 */

import { mkdtempSync, readFileSync, writeFileSync } from 'node:fs'
import { register } from 'node:module'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath, pathToFileURL } from 'node:url'

// 上游 TS 内部按 ESM 惯例写 `./x.js`；直接跑源码时用钩子把它指到同名 .ts。
register('./ts_resolve_hook.mjs', import.meta.url)

const HERE = dirname(fileURLToPath(import.meta.url))
const VENDOR = join(HERE, '..', '..', 'vendor', 'digital-life-core')

const moduleUrl = (...parts) => pathToFileURL(join(VENDOR, ...parts)).href

const SLICES = [
  // [名字, 文件, 起始行, 结束行, 需要补的 import, 片内未导出但要对拍的名字]
  ['core', 'index.ts', 195, 360, [], ['formatDuration']],
  ['gap', 'index.ts', 1482, 1803, [], ['pickCandidate', 'charBigrams', 'splitSentences', 'isMeaningful']],
  ['reqerr', 'index.ts', 1813, 1836, [], []],
  ['will', 'index.ts', 1840, 2047, [
    `import { clamp } from '${moduleUrl('src', 'chemistry-core.ts')}'`,
    "import { randomUUID } from 'node:crypto'",
  ], ['normalizeGap', 'normalizeCommitment']],
  ['dream', 'index.ts', 2480, 2546, [], ['emptyDream']],
]

function buildSlices() {
  const scratch = mkdtempSync(join(tmpdir(), 'dlc-oracle-'))
  const built = {}
  for (const [name, file, start, end, prelude, exposes] of SLICES) {
    const lines = readFileSync(join(VENDOR, file), 'utf8').split('\n')
    const body = lines.slice(start - 1, end).join('\n')
    // 上游这些函数是模块私有的；只在切片尾部补一行 `export { ... }`，
    // 让它们能被取到——不改函数体一个字符。
    const needed = exposes.filter((name) => !body.includes(`export function ${name}`))
    const trailer = needed.length ? `\nexport { ${needed.join(', ')} }\n` : ''
    const target = join(scratch, `slice-${name}.ts`)
    writeFileSync(target, `${prelude.join('\n')}\n${body}\n${trailer}`, 'utf8')
    built[name] = target
  }
  return built
}

const slices = buildSlices()

const [
  chemistryCore,
  jsonSafe,
  sleepEnergy,
  epiphany,
  memoryAffinity,
  core,
  gap,
  reqerr,
  will,
  dream,
] = await Promise.all([
  import(moduleUrl('src', 'chemistry-core.ts')),
  import(moduleUrl('src', 'json-safe.ts')),
  import(moduleUrl('src', 'sleep-energy.ts')),
  import(moduleUrl('src', 'epiphany.ts')),
  import(moduleUrl('src', 'organs', 'memory-affinity.ts')),
  import(pathToFileURL(slices.core).href),
  import(pathToFileURL(slices.gap).href),
  import(pathToFileURL(slices.reqerr).href),
  import(pathToFileURL(slices.will).href),
  import(pathToFileURL(slices.dream).href),
])

const setToArray = (value) => [...value]
const mapToObject = (map) => Object.fromEntries(map)

const OPS = {
  // ── index.ts 文本层 ───────────────────────────────────────────────
  'text.stripMarkdown': (a) => gap.stripMarkdown(a.text),
  'text.normalizeForCompare': (a) => gap.normalizeForCompare(a.text),
  'text.charBigrams': (a) => setToArray(gap.charBigrams(a.text)).sort(),  // JS 默认排序 = UTF-16 code unit 序
  'text.textSimilarity': (a) => gap.textSimilarity(a.a, a.b),
  'text.splitSentences': (a) => gap.splitSentences(a.text),
  'text.isMeaningful': (a) => gap.isMeaningful(a.text),

  // ── index.ts 缺口链 ───────────────────────────────────────────────
  'gap.isSelfReferential': (a) => gap.isSelfReferential(a.text),
  'gap.hasActionIntent': (a) => gap.hasActionIntent(a.text),
  'gap.hasUnknownClaim': (a) => gap.hasUnknownClaim(a.text),
  'gap.isExpository': (a) => gap.isExpository(a.text),
  'gap.isGapWorthy': (a) => gap.isGapWorthy(a.sentence, a.patterns ?? []),
  'gap.findGapSentence': (a) => gap.findGapSentence(a.text, a.patterns ?? [], a.maxLen ?? 100),
  'gap.findIgnoranceSnippet': (a) => gap.findIgnoranceSnippet(a.text, a.patterns ?? [], a.maxLen ?? 100),
  'gap.classifyFailure': (a) => gap.classifyFailure(a.error),
  'gap.classifyRequestError': (a) => reqerr.classifyRequestError(a.payload),
  'gap.failureGapSummary': (a) => will.failureGapSummary(a.reason, a.override ?? null),
  'gap.normalizeGap': (a) => {
    const normalized = will.normalizeGap({ ...a.gap })
    // id / created_at 是上游的时钟与随机源，对拍时由两边统一占位。
    return {
      ...normalized,
      id: typeof a.gap.id === 'string' ? normalized.id : '<random-gap-id>',
      created_at: typeof a.gap.created_at === 'string' ? normalized.created_at : '<now>',
    }
  },

  // ── index.ts 意志 / 承诺 / 唤醒 ────────────────────────────────────
  'will.matchToolPattern': (a) => core.matchToolPattern(a.name, a.pattern),
  'will.normalizeGatedTools': (a) => core.normalizeGatedTools(a.raw),
  'will.isGatedByCommitment': (a) =>
    core.isGatedByCommitment(a.name, a.gatedTools, a.planExemptTools),
  'will.formatDuration': (a) => core.formatDuration(a.ms),
  'will.buildWillPrompt': (a) => will.buildWillPrompt(a.summary, a.tension, a.requirePlan),
  'will.buildWillMessage': (a) => withPlaceholderId(will.buildWillMessage(a.prompt, a.summary, a.presentation ?? 'notice')),
  'will.buildWakeSignal': (a) => withPlaceholderId(will.buildWakeSignal(a.presentation ?? 'user', a.fallback ?? null)),
  'will.normalizeCommitment': (a) => {
    const out = will.normalizeCommitment({ ...a.commitment })
    // 上游缺字段时取当前时刻；对拍时两边统一占位，否则比的是时钟。
    if (typeof a.commitment?.created_at !== 'string') out.created_at = '<now>'
    if (typeof a.commitment?.updated_at !== 'string') out.updated_at = '<now>'
    return out
  },
  'will.constants': () => ({
    LIFE_SUPPORT_TOOLS: setToArray(core.LIFE_SUPPORT_TOOLS).sort(),
    NATIVE_SURVIVAL_TOOLS: setToArray(core.NATIVE_SURVIVAL_TOOLS).sort(),
    DEFAULT_GATED_TOOLS: core.DEFAULT_GATED_TOOLS,
    DEFAULT_COMMITMENT_TTL_MINUTES: core.DEFAULT_COMMITMENT_TTL_MINUTES,
    WAKE_SOURCE_KIND: will.WAKE_SOURCE_KIND,
    WAKE_TRIGGER_TEXT: will.WAKE_TRIGGER_TEXT,
  }),

  // ── index.ts 梦境 ────────────────────────────────────────────────
  'dream.parseLastDream': (a) => dream.parseLastDream(a.raw),
  'dream.emptyDream': (a) => dream.emptyDream(a.reason),

  // ── src/chemistry-core.ts ────────────────────────────────────────
  'chemistry.clamp': (a) => chemistryCore.clamp(a.value, a.min ?? 0, a.max ?? 100),
  'chemistry.decayToward': (a) =>
    chemistryCore.decayToward(a.current, a.baseline, a.elapsedMs, a.halfLifeMs),
  'chemistry.normalizeTemperament': (a) =>
    chemistryCore.normalizeTemperament(a.raw),
  'chemistry.applyMetabolism': (a) =>
    chemistryCore.applyMetabolism(a.baseCost, chemistryCore.normalizeTemperament(a.temperament)),
  'chemistry.driveSerotonin': (a) => chemistryCore.driveSerotonin({ ...a.input }),

  // ── src/epiphany.ts ──────────────────────────────────────────────
  'epiphany.resolveSolvedConcepts': (a) => {
    const out = epiphany.resolveSolvedConcepts(a.solves ?? [])
    return { concepts: [...out.concepts].sort(), unknown: out.unknown }
  },
  'epiphany.resolveEpiphanyConfig': (a) => epiphany.resolveEpiphanyConfig(a.user),
  'epiphany.matchConcepts': (a) => epiphany.matchConcepts(a.text).sort(),
  'epiphany.matchDeficiency': (a) =>
    a.phrases ? epiphany.matchDeficiency(a.text, a.phrases) : epiphany.matchDeficiency(a.text),
  'epiphany.conceptWeights': (a) =>
    Object.fromEntries([...epiphany.conceptWeights(a.signal)].sort(([x], [y]) => (x < y ? -1 : 1))),
  'epiphany.scoreEpiphany': (a) => epiphany.scoreEpiphany(a.summary, a.signal, a.config),
  'epiphany.findEpiphanies': (a) => epiphany.findEpiphanies(a.candidates, a.signal, a.config),

  // ── src/organs/memory-affinity.ts ────────────────────────────────
  'affinity.splitMemoryEntries': (a) => memoryAffinity.splitMemoryEntries(a.text),
  'affinity.memoryAffinity': (a) =>
    memoryAffinity.memoryAffinity(
      a.entry,
      a.dopamine,
      a.cortisol,
      a.options ?? memoryAffinity.DEFAULT_ATTENTION_OPTIONS,
      a.anchorTags ?? [],
    ),
  'affinity.formatHormoneSnapshot': (a) => memoryAffinity.formatHormoneSnapshot(a.dopamine, a.cortisol),
  'affinity.anchorKey': (a) => memoryAffinity.anchorKey(a.text),
  'affinity.attentionWeights': (a) =>
    memoryAffinity.attentionWeights(a.cortisol, a.profile ?? memoryAffinity.DEFAULT_ATTENTION_OPTIONS),
  'affinity.classifyAttention': (a) =>
    memoryAffinity.classifyAttention(
      a.entry,
      a.tags ?? [],
      a.options ?? memoryAffinity.DEFAULT_ATTENTION_OPTIONS,
      a.anchorCortisol,
    ),
  'affinity.rankScore': (a) => memoryAffinity.rankScore(a.index, a.decay ?? memoryAffinity.DEFAULT_RANK_DECAY),
  'affinity.planRecallBudget': (a) =>
    memoryAffinity.planRecallBudget(a.lengths, a.budgetChars, a.maxChars, a.minChars),
  'affinity.rewriteRecall': (a) => {
    const anchors = a.anchors ?? {}
    return memoryAffinity.rewriteRecall({
      entries: a.entries,
      dopamine: a.dopamine,
      cortisol: a.cortisol,
      options: a.options ?? memoryAffinity.DEFAULT_ATTENTION_OPTIONS,
      anchorFor: (entry) => anchors[entry],
      maxChars: a.maxChars,
      budgetChars: a.budgetChars,
      minChars: a.minChars,
      rankDecay: a.rankDecay,
    })
  },

  // ── src/sleep-energy.ts ──────────────────────────────────────────
  'sleep.isQuietHour': (a) => sleepEnergy.isQuietHour(a.ms, a.quietHours ?? null),
  'sleep.settleRest': (a) =>
    sleepEnergy.settleRest({
      energy: a.energy,
      maxEnergy: a.maxEnergy,
      elapsedMs: a.elapsedMs,
      nowMs: a.nowMs,
      frozen: a.frozen,
      config: { ...sleepEnergy.DEFAULT_SLEEP_CONFIG, ...(a.config ?? {}) },
    }),

  // ── src/json-safe.ts ─────────────────────────────────────────────
  'json.toLosslessJson': (a) => {
    const out = jsonSafe.toLosslessJson(a.value)
    return out === undefined ? '<undefined>' : out
  },
  'json.sanitizeText': (a) => jsonSafe.sanitizeText(a.text, a.maxLength),
  'json.truncateSafe': (a) => jsonSafe.truncateSafe(a.text, a.maxLength),
}

/** uuid 换占位符：两边各自生成 uuid，值本身不可比，形状与其余字段才可比。 */
function withPlaceholderId(message) {
  return { ...message, id: '<uuid>' }
}

async function main() {
  const chunks = []
  for await (const chunk of process.stdin) chunks.push(chunk)
  const raw = Buffer.concat(chunks).toString('utf8').trim()
  const requests = raw ? JSON.parse(raw) : []
  const results = []
  for (const request of requests) {
    try {
      const handler = OPS[request.op]
      if (!handler) throw new Error(`unknown op: ${request.op}`)
      const result = await handler(request.args ?? {})
      results.push({ ok: true, result: result === undefined ? null : result })
    } catch (error) {
      results.push({ ok: false, error: `${error?.name ?? 'Error'}: ${error?.message ?? error}` })
    }
  }
  process.stdout.write(JSON.stringify(results))
}

await main()
