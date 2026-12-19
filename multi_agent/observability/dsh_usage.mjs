#!/usr/bin/env node
// 汇总 DSH 会话日志里的 provider-reported token usage（按时间窗）。
//
// DSH 会把每次 assistant/message 的 usage 写进 session.v4.jsonl.zstd：
//   assistant/message.data.usage = {inputTokens, outputTokens,
//                                   cacheReadTokens, cacheWriteTokens, totalTokens}
// provider/model 在同一会话的前一个 request/header 里。这里只读 token 数，
// 不读消息正文，不把 prompt/响应内容带出来。

import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import zlib from 'node:zlib'

function arg(name, fallback) {
  const i = process.argv.indexOf(name)
  return i >= 0 && i + 1 < process.argv.length ? process.argv[i + 1] : fallback
}

const sessionsDir = arg('--sessions', process.env.DSH_SESSIONS_DIR
  || path.join(process.env.DSH_HOME || path.join(os.homedir(), '.dsh'), 'sessions'))
const since = new Date(arg('--since', new Date(Date.now() - 24 * 3600 * 1000).toISOString()))
const until = new Date(arg('--until', new Date().toISOString()))
const presetsArg = arg('--presets', process.env.DSH_USAGE_PRESETS || '')
const rawPresets = String(presetsArg || '').trim()
const sessionIdsArg = arg('--session-ids', process.env.DSH_USAGE_SESSION_IDS || '')
const allowedSessionIds = new Set(String(sessionIdsArg || '').split(',')
  .map((x) => x.trim()).filter(Boolean))
const bySession = process.argv.includes('--by-session')
const allPresets = rawPresets === '' || rawPresets === '*' || rawPresets.toLowerCase() === 'all'
const wantedPresets = allPresets ? new Set()
  : new Set(rawPresets.split(',').map((x) => x.trim()).filter(Boolean))
const sinceMs = since.getTime()
const untilMs = until.getTime()

function walk(dir) {
  const out = []
  let entries
  try {
    entries = fs.readdirSync(dir, { withFileTypes: true })
  } catch {
    return out
  }
  for (const entry of entries) {
    const p = path.join(dir, entry.name)
    if (entry.isDirectory()) out.push(...walk(p))
    else if (entry.name.endsWith('.jsonl.zstd') || entry.name.endsWith('.jsonl')) out.push(p)
  }
  return out
}

function readText(file) {
  const raw = fs.readFileSync(file)
  if (file.endsWith('.zstd')) return zlib.zstdDecompressSync(raw).toString('utf8')
  return raw.toString('utf8')
}

const rows = new Map()
const sessionRows = new Map()
const seen = new Set()
let filesScanned = 0
let filesSkipped = 0
let duplicateMessages = 0
const errors = []

for (const file of walk(sessionsDir)) {
  let stat
  try {
    stat = fs.statSync(file)
  } catch {
    continue
  }
  // 文件最后写入早于窗口起点，不可能含窗口内的调用
  if (stat.mtimeMs < sinceMs - 60_000) continue
  filesScanned += 1
  const sessId = path.basename(path.dirname(file))
  let lines
  try {
    lines = readText(file).split('\n')
  } catch (err) {
    errors.push(`${file}: ${err instanceof Error ? err.message : String(err)}`)
    filesSkipped += 1
    continue
  }
  let provider = ''
  let model = ''
  let preset = ''
  let presetSeen = false
  for (const line of lines) {
    if (!line.trim()) continue
    let ev
    try {
      ev = JSON.parse(line)
    } catch {
      continue
    }
    if (ev.type === 'request/header') {
      const cfg = ev.data?.header?.config || {}
      if (cfg.provider) provider = String(cfg.provider)
      if (cfg.model) model = String(cfg.model)
      continue
    }
    if (ev.type === 'session') {
      preset = String(ev.agentPreset || ev.data?.agentPreset || '')
      presetSeen = true
      continue
    }
    if (ev.type !== 'assistant/message') continue
    // 可按 preset 或会话 id 过滤；不传则统计全部会话（由调用方归属到项目/开发）。
    const matchPreset = allPresets || wantedPresets.has(preset)
    const matchSession = allowedSessionIds.size > 0 && allowedSessionIds.has(sessId)
    if (!(matchPreset || matchSession)) continue
    const at = Number(ev.time)
    if (!Number.isFinite(at) || at < sinceMs || at >= untilMs) continue
    const usage = ev.data?.usage || {}
    const input = Number(usage.inputTokens || 0)
    const output = Number(usage.outputTokens || 0)
    const read = Number(usage.cacheReadTokens || 0)
    const write = Number(usage.cacheWriteTokens || 0)
    if (!(input || output || read || write)) continue
    const msgId = ev.data?.message?.id || `${path.basename(path.dirname(file))}:${ev.seq ?? ''}`
    if (seen.has(msgId)) {
      duplicateMessages += 1
      continue
    }
    seen.add(msgId)
    const useModel = String(ev.data?.message?.model || model || '未知模型')
    const useProvider = String(ev.data?.provider || provider || '')
    if (bySession) {
      const sk = `${sessId}|${preset}|${useProvider}|${useModel}`
      if (!sessionRows.has(sk)) {
        sessionRows.set(sk, {
          session_id: sessId, preset, provider: useProvider, model: useModel,
          calls: 0, prompt: 0, cached: 0, completion: 0,
        })
      }
      const sr = sessionRows.get(sk)
      sr.calls += 1
      sr.prompt += input + read + write
      sr.cached += read
      sr.completion += output
    }
    const key = `${useProvider}|${useModel}`
    if (!rows.has(key)) {
      rows.set(key, {
        provider: useProvider,
        model: useModel,
        calls: 0,
        input: 0,
        cache_read: 0,
        cache_write: 0,
        output: 0,
        prompt: 0,
        cached: 0,
        completion: 0,
      })
    }
    const row = rows.get(key)
    row.calls += 1
    row.input += input
    row.cache_read += read
    row.cache_write += write
    row.output += output
    // UsageLedger 的 prompt 是总输入（含缓存）；cached 是 prompt 的子集。
    // DSH 的 inputTokens 不含 cacheRead/cacheWrite，按 total 拼回总输入。
    row.prompt += input + read + write
    row.cached += read
    row.completion += output
  }
}

const outRows = [...rows.values()].sort((a, b) => (b.prompt + b.completion) - (a.prompt + a.completion))
const result = {
  sessions_dir: sessionsDir,
  since: since.toISOString(),
  until: until.toISOString(),
  files_scanned: filesScanned,
  files_skipped: filesSkipped,
  duplicate_messages: duplicateMessages,
  calls: outRows.reduce((n, r) => n + r.calls, 0),
  rows: outRows,
  presets_filter: presetsArg || 'all',
  session_ids_filter: sessionIdsArg || '',
  errors,
}
if (bySession) result.sessions = [...sessionRows.values()]
process.stdout.write(JSON.stringify(result))
