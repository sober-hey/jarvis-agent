#!/usr/bin/env node
/**
 * 录制器：拿 node 直接跑上游原文，把答案写进回放语料（不需要 python）。
 *
 * 为什么单独写一个：录制这一步只需要 node 和 vendor/ 里的上游源码，
 * 而回放（pytest）在服务器上跑。把录制绑死到某个 python 版本上，
 * 换台机器就得先修解释器，是不必要的耦合。
 *
 * 用法：
 *   node packaging/dlc_port/record_corpus.mjs \
 *       packaging/dlc_port/fixtures/gaps_corpus.jsonl \
 *       packaging/dlc_port/fixtures/gaps_corpus_recorded.jsonl
 *
 * 输出格式与 parity.record 一致：一行 {"op","args","result"}，ASCII 转义。
 */

import { spawnSync } from 'node:child_process'
import { readFileSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const [source, target] = process.argv.slice(2)
if (!source || !target) {
  console.error('用法: node record_corpus.mjs <cases.jsonl> <recorded.jsonl>')
  process.exit(2)
}

const cases = readFileSync(source, 'utf8')
  .split('\n')
  .map((line) => line.trim())
  .filter((line) => line && !line.startsWith('//'))
  .map((line) => JSON.parse(line))

const request = cases.map(({ op, args }) => ({ op, args: args ?? {} }))
const run = spawnSync(process.execPath, [join(HERE, 'node_oracle.mjs')], {
  input: JSON.stringify(request),
  encoding: 'utf8',
  maxBuffer: 64 * 1024 * 1024,
})
if (run.status !== 0) {
  console.error(run.stderr || `oracle exited ${run.status}`)
  process.exit(1)
}
const answers = JSON.parse(run.stdout)
if (answers.length !== cases.length) {
  console.error(`答案条数 ${answers.length} != 语料条数 ${cases.length}`)
  process.exit(1)
}
const lines = cases.map((c, i) => {
  const answer = answers[i]
  if (answer?.ok !== true) {
    console.error(`#${i} ${c.op} 上游报错：${answer?.error}`)
    process.exit(1)
  }
  return JSON.stringify({ op: c.op, args: c.args ?? {}, result: answer.result })
})
writeFileSync(target, lines.join('\n') + '\n', 'utf8')
console.log(`${lines.length} recorded -> ${target}`)
