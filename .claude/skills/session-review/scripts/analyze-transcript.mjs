#!/usr/bin/env node
// Summarize a Claude Code session transcript (~/.claude/projects/*/<sessionId>.jsonl)
// into a compact markdown report of token usage, heavy turns, and repeat patterns.
//
// Usage:
//   node analyze-transcript.mjs <sessionId>              # full summary
//   node analyze-transcript.mjs <sessionId> --turn <N>   # drill into one turn
//   node analyze-transcript.mjs --find <marker>          # locate session file(s) containing a string
//
// Numbers are computed deterministically here so the reviewing agent never has to
// read the raw (often multi-MB) transcript itself.

import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const PROJECTS_DIR = path.join(os.homedir(), '.claude', 'projects');

// Price ratios relative to base input tokens; identical across current Claude models,
// so "weighted" = input-token-equivalent cost regardless of which model ran.
const WEIGHT = { input: 1, cacheWrite5m: 1.25, cacheWrite1h: 2, cacheRead: 0.1, output: 5 };
const CACHE_SPIKE_THRESHOLD = 10_000;
const TOP_N = 8;
const EXCERPT_LEN = 140;
const CORRECTION_RE = /(아니(요|야|라)?[\s,.]|다시|말했잖|그게 아니|왜 또|또\s|안 ?됐|틀렸|잘못|여전히|아직도|still|again|wrong|not what i)/i;

function die(msg) {
  console.error(msg);
  process.exit(1);
}

function findSessionFile(sessionId) {
  for (const dir of fs.readdirSync(PROJECTS_DIR)) {
    const candidate = path.join(PROJECTS_DIR, dir, `${sessionId}.jsonl`);
    if (fs.existsSync(candidate)) return candidate;
  }
  return null;
}

function findByMarker(marker) {
  const hits = [];
  for (const dir of fs.readdirSync(PROJECTS_DIR)) {
    const full = path.join(PROJECTS_DIR, dir);
    if (!fs.statSync(full).isDirectory()) continue;
    for (const f of fs.readdirSync(full)) {
      if (!f.endsWith('.jsonl')) continue;
      const p = path.join(full, f);
      if (fs.readFileSync(p, 'utf8').includes(marker)) hits.push(p);
    }
  }
  return hits;
}

function readJsonl(file) {
  return fs
    .readFileSync(file, 'utf8')
    .split('\n')
    .filter(Boolean)
    .map((l) => {
      try {
        return JSON.parse(l);
      } catch {
        return null;
      }
    })
    .filter(Boolean);
}

function usageOf(u = {}) {
  const cc = u.cache_creation || {};
  const write1h = cc.ephemeral_1h_input_tokens ?? 0;
  const write5m = cc.ephemeral_5m_input_tokens ?? Math.max(0, (u.cache_creation_input_tokens ?? 0) - write1h);
  const r = {
    input: u.input_tokens ?? 0,
    cacheWrite: (u.cache_creation_input_tokens ?? 0),
    cacheWrite1h: write1h,
    cacheWrite5m: write5m,
    cacheRead: u.cache_read_input_tokens ?? 0,
    output: u.output_tokens ?? 0,
  };
  r.context = r.input + r.cacheWrite + r.cacheRead;
  r.weighted =
    r.input * WEIGHT.input +
    r.cacheWrite5m * WEIGHT.cacheWrite5m +
    r.cacheWrite1h * WEIGHT.cacheWrite1h +
    r.cacheRead * WEIGHT.cacheRead +
    r.output * WEIGHT.output;
  return r;
}

function addUsage(acc, u) {
  for (const k of ['input', 'cacheWrite', 'cacheWrite1h', 'cacheWrite5m', 'cacheRead', 'output', 'weighted']) {
    acc[k] = (acc[k] ?? 0) + u[k];
  }
  return acc;
}

function stripNoise(text) {
  return text
    .replace(/<system-reminder>[\s\S]*?<\/system-reminder>/g, '')
    .replace(/<command-message>[\s\S]*?<\/command-message>/g, '')
    .replace(/\s+/g, ' ')
    .trim();
}

function promptText(rec) {
  const c = rec.message?.content;
  if (typeof c === 'string') return c;
  if (Array.isArray(c)) {
    if (c.some((b) => b.type === 'tool_result')) return null;
    return c.filter((b) => b.type === 'text').map((b) => b.text).join('\n');
  }
  return null;
}

function labelPrompt(raw) {
  if (raw.startsWith('<task-notification>')) {
    const s = raw.match(/<summary>([\s\S]*?)<\/summary>/);
    return `[task-notification] ${s ? s[1] : ''}`;
  }
  const cmd = raw.match(/<command-name>([\s\S]*?)<\/command-name>/);
  const args = raw.match(/<command-args>([\s\S]*?)<\/command-args>/);
  if (cmd) return `[${cmd[1].trim()}] ${args ? stripNoise(args[1]) : ''}`;
  return stripNoise(raw);
}

function summarizeInput(input = {}) {
  if (input.file_path) return input.file_path + (input.offset || input.limit ? ` (offset ${input.offset ?? 0}, limit ${input.limit ?? '-'})` : '');
  if (input.command) return input.command.replace(/\s+/g, ' ').slice(0, 160);
  if (input.pattern) return `${input.pattern}${input.path ? ` @ ${input.path}` : ''}`;
  if (input.description) return input.description;
  if (input.skill) return input.skill;
  return JSON.stringify(input).slice(0, 160);
}

function resultChars(content) {
  if (typeof content === 'string') return content.length;
  if (Array.isArray(content)) {
    return content.reduce((n, b) => n + (b.type === 'text' ? b.text.length : b.type === 'image' ? 0 : JSON.stringify(b).length), 0);
  }
  return 0;
}

function resultHead(content, n = 300) {
  const text = typeof content === 'string' ? content : Array.isArray(content) ? content.filter((b) => b.type === 'text').map((b) => b.text).join('\n') : '';
  return text.slice(0, n).replace(/\s+/g, ' ');
}

// Walk records into turns (one per human/notification prompt) with API calls and tool calls attached.
function parse(records) {
  const turns = [];
  const toolUses = new Map(); // tool_use_id -> tool record
  const seenMsg = new Set();
  const compactions = [];
  let turn = null;
  let firstCall = null;
  let prevCallTs = null;

  const ensureTurn = (ts) => {
    if (!turn) {
      turn = { idx: turns.length + 1, ts, prompt: '(session start)', calls: [], tools: [], usage: {} };
      turns.push(turn);
    }
  };

  const seenUuid = new Set();
  for (const rec of records) {
    // Compaction re-appends the preserved segment with the same uuids; count each record once.
    if (rec.uuid) {
      if (seenUuid.has(rec.uuid)) continue;
      seenUuid.add(rec.uuid);
    }
    if (rec.type === 'system' && rec.subtype === 'compact_boundary') {
      compactions.push({ turn: turn?.idx ?? 0, ts: rec.timestamp, trigger: rec.compactMetadata?.trigger, preTokens: rec.compactMetadata?.preTokens });
      continue;
    }
    if (rec.type === 'user' && !rec.isMeta && !rec.isSidechain && !rec.isCompactSummary) {
      const raw = promptText(rec);
      if (raw !== null && raw.trim() && !/^<local-command-(stdout|caveat)>/.test(raw.trim())) {
        turn = { idx: turns.length + 1, ts: rec.timestamp, prompt: labelPrompt(raw), rawPrompt: raw, calls: [], tools: [], usage: {} };
        turns.push(turn);
        continue;
      }
    }
    if (rec.type === 'assistant') {
      ensureTurn(rec.timestamp);
      const m = rec.message || {};
      // '<synthetic>' messages are client-generated placeholders with no real API usage.
      if (m.id && !seenMsg.has(m.id) && m.model !== '<synthetic>') {
        seenMsg.add(m.id);
        const u = usageOf(m.usage);
        const gapMin = prevCallTs ? (Date.parse(rec.timestamp) - Date.parse(prevCallTs)) / 60000 : 0;
        const call = { ts: rec.timestamp, model: m.model, u, gapMin };
        prevCallTs = rec.timestamp;
        if (!firstCall) firstCall = call;
        turn.calls.push(call);
        addUsage(turn.usage, u);
      }
      for (const b of m.content || []) {
        if (b.type === 'tool_use' && !toolUses.has(b.id)) {
          const t = { id: b.id, name: b.name, input: b.input, summary: summarizeInput(b.input), turn: turn.idx, chars: 0, isError: false, denied: false };
          toolUses.set(b.id, t);
          turn.tools.push(t);
        }
      }
      continue;
    }
    if (rec.type === 'user' && Array.isArray(rec.message?.content)) {
      for (const b of rec.message.content) {
        if (b.type !== 'tool_result') continue;
        const t = toolUses.get(b.tool_use_id);
        if (!t) continue;
        t.chars = resultChars(b.content);
        t.head = resultHead(b.content);
        t.isError = !!b.is_error;
        t.denied = !!rec.toolDenialKind;
      }
    }
  }
  return { turns, compactions, firstCall, tools: [...toolUses.values()] };
}

const fmt = (n) => Math.round(n).toLocaleString('en-US');
const kTok = (n) => `${(n / 1000).toFixed(1)}k`;
const approxTok = (chars) => `~${kTok(chars / 4)}`;
const hhmm = (ts) => (ts ? new Date(ts).toLocaleString('sv-SE', { hour12: false }).slice(5, 16) : '-');

function subagentSummaries(sessionFile) {
  const dir = path.join(path.dirname(sessionFile), path.basename(sessionFile, '.jsonl'), 'subagents');
  if (!fs.existsSync(dir)) return [];
  return fs
    .readdirSync(dir)
    .filter((f) => f.endsWith('.jsonl'))
    .map((f) => {
      const metaPath = path.join(dir, f.replace(/\.jsonl$/, '.meta.json'));
      const meta = fs.existsSync(metaPath) ? JSON.parse(fs.readFileSync(metaPath, 'utf8')) : {};
      const records = readJsonl(path.join(dir, f));
      const seen = new Set();
      const usage = {};
      let calls = 0;
      let maxCtx = 0;
      const tools = [];
      for (const r of records) {
        if (r.type !== 'assistant') continue;
        const m = r.message || {};
        if (m.id && !seen.has(m.id)) {
          seen.add(m.id);
          const u = usageOf(m.usage);
          addUsage(usage, u);
          maxCtx = Math.max(maxCtx, u.context);
          calls++;
        }
        for (const b of m.content || []) if (b.type === 'tool_use') tools.push(b.name);
      }
      return { file: f, meta, usage, calls, maxCtx, toolCount: tools.length };
    });
}

function printSummary(sessionFile) {
  const records = readJsonl(sessionFile);
  const { turns, compactions, firstCall, tools } = parse(records);
  const total = turns.reduce((acc, t) => addUsage(acc, { ...{ input: 0, cacheWrite: 0, cacheWrite1h: 0, cacheWrite5m: 0, cacheRead: 0, output: 0, weighted: 0 }, ...t.usage }), {});
  const allCalls = turns.flatMap((t) => t.calls);
  const models = [...new Set(allCalls.map((c) => c.model).filter(Boolean))];
  const title = records.filter((r) => r.type === 'custom-title').pop()?.customTitle ?? records.filter((r) => r.type === 'ai-title').pop()?.aiTitle;
  const subs = subagentSummaries(sessionFile);
  const subWeighted = subs.reduce((n, s) => n + (s.usage.weighted ?? 0), 0);

  const out = [];
  out.push(`# Transcript stats: ${path.basename(sessionFile, '.jsonl')}`);
  out.push(`title: ${title ?? '-'} · models: ${models.join(', ') || '-'} · span: ${hhmm(turns[0]?.ts)} → ${hhmm(allCalls.at(-1)?.ts)}`);
  out.push(`weights (input-token equivalents): input ${WEIGHT.input}, cache-write 5m ${WEIGHT.cacheWrite5m} / 1h ${WEIGHT.cacheWrite1h}, cache-read ${WEIGHT.cacheRead}, output ${WEIGHT.output}`);
  out.push('');
  out.push('## Totals');
  out.push(`- prompts/turns: ${turns.length} · API calls: ${allCalls.length} · tool calls: ${tools.length} · compactions: ${compactions.length}`);
  out.push(`- main: input ${fmt(total.input)} · cache-write ${fmt(total.cacheWrite)} · cache-read ${fmt(total.cacheRead)} · output ${fmt(total.output)} · **weighted ${fmt(total.weighted)}**`);
  if (total.weighted) {
    const pct = (v) => `${((100 * v) / total.weighted).toFixed(0)}%`;
    out.push(`- weighted breakdown: cache-read ${pct(total.cacheRead * WEIGHT.cacheRead)} · cache-write ${pct(total.cacheWrite5m * WEIGHT.cacheWrite5m + total.cacheWrite1h * WEIGHT.cacheWrite1h)} · output ${pct(total.output * WEIGHT.output)} · uncached input ${pct(total.input * WEIGHT.input)}`);
  }
  out.push(`- subagents: ${subs.length} · weighted ${fmt(subWeighted)} (${total.weighted + subWeighted ? ((100 * subWeighted) / (total.weighted + subWeighted)).toFixed(0) : 0}% of session total)`);
  if (firstCall) out.push(`- fixed overhead (context of first API call ≈ system prompt + tools + memory + rules): ${kTok(firstCall.u.context)} tokens, re-sent (as cache read) on every call`);
  out.push(`- peak context: ${kTok(Math.max(0, ...allCalls.map((c) => c.u.context)))}`);
  if (compactions.length) {
    out.push(`- compactions: ${compactions.map((c) => `turn ${c.turn} (${c.trigger}, pre ${kTok(c.preTokens ?? 0)})`).join('; ')}`);
  }

  out.push('');
  out.push('## Turns (cost attributed to the prompt that started them)');
  out.push('| # | time | prompt | calls | weighted | output | max ctx | cache-write | tools |');
  out.push('|---|---|---|---|---|---|---|---|---|');
  for (const t of turns) {
    if (!t.calls.length && !t.tools.length && !t.prompt.startsWith('[Request interrupted')) continue;
    const toolCounts = Object.entries(t.tools.reduce((m, x) => ((m[x.name] = (m[x.name] ?? 0) + 1), m), {}))
      .map(([k, v]) => `${k}×${v}`)
      .join(' ');
    const maxCtx = Math.max(0, ...t.calls.map((c) => c.u.context));
    const prompt = t.prompt.slice(0, EXCERPT_LEN).replace(/\|/g, '/');
    out.push(`| ${t.idx} | ${hhmm(t.ts)} | ${prompt} | ${t.calls.length} | ${fmt(t.usage.weighted ?? 0)} | ${fmt(t.usage.output ?? 0)} | ${kTok(maxCtx)} | ${fmt(t.usage.cacheWrite ?? 0)} | ${toolCounts} |`);
  }

  out.push('');
  out.push(`## Top ${TOP_N} largest tool results (main thread)`);
  for (const t of [...tools].sort((a, b) => b.chars - a.chars).slice(0, TOP_N)) {
    out.push(`- turn ${t.turn} · ${t.name} · ${fmt(t.chars)} chars (${approxTok(t.chars)} tok) · ${t.summary}`);
  }

  out.push('');
  out.push(`## Cache-write spikes (> ${fmt(CACHE_SPIKE_THRESHOLD)} tokens written after the first call)`);
  const spikes = turns.flatMap((t) => t.calls.filter((c) => c !== firstCall && c.u.cacheWrite > CACHE_SPIKE_THRESHOLD).map((c) => ({ t, c })));
  if (!spikes.length) out.push('- none');
  for (const { t, c } of spikes) {
    out.push(`- turn ${t.idx} · ${hhmm(c.ts)} · wrote ${kTok(c.u.cacheWrite)} (ctx ${kTok(c.u.context)}) · gap since previous call ${c.gapMin.toFixed(0)} min`);
  }

  out.push('');
  out.push('## Repeat patterns');
  const byKey = (filterFn, keyFn) => {
    const m = new Map();
    for (const t of tools.filter(filterFn)) {
      const k = keyFn(t);
      m.set(k, [...(m.get(k) ?? []), t]);
    }
    return [...m.entries()].filter(([, v]) => v.length > 1).sort((a, b) => b[1].length - a[1].length);
  };
  const normPath = (p) => (p ?? '').replace(/\\/g, '/').toLowerCase();
  const reads = byKey((t) => t.name === 'Read', (t) => normPath(t.input?.file_path));
  out.push(`- files Read more than once: ${reads.length ? '' : 'none'}`);
  for (const [k, v] of reads.slice(0, 12)) out.push(`  - ${k} ×${v.length} (turns ${v.map((x) => x.turn).join(',')}; ${fmt(v.reduce((n, x) => n + x.chars, 0))} chars total)`);
  const cmds = byKey((t) => ['Bash', 'PowerShell'].includes(t.name), (t) => t.input?.command?.trim());
  out.push(`- identical shell commands run more than once: ${cmds.length ? '' : 'none'}`);
  for (const [k, v] of cmds.slice(0, 10)) out.push(`  - ×${v.length} (turns ${v.map((x) => x.turn).join(',')}) \`${k.replace(/\s+/g, ' ').slice(0, 140)}\``);
  const isHookBlock = (t) => /^\s*(PreToolUse|PostToolUse)[^\n]*hook/i.test(t.head ?? '');
  const hookBlocks = tools.filter((t) => t.isError && isHookBlock(t));
  out.push(`- tool calls blocked by hooks: ${hookBlocks.length}`);
  for (const h of hookBlocks.slice(0, 8)) out.push(`  - turn ${h.turn} · ${h.name} · ${h.summary.slice(0, 120)}`);
  const errors = tools.filter((t) => t.isError && !isHookBlock(t));
  out.push(`- other tool errors: ${errors.length}${errors.length ? ` (${Object.entries(errors.reduce((m, x) => ((m[x.name] = (m[x.name] ?? 0) + 1), m), {})).map(([k, v]) => `${k}×${v}`).join(', ')})` : ''}`);
  for (const e of errors.slice(0, 10)) out.push(`  - turn ${e.turn} · ${e.name} · ${e.summary.slice(0, 100)} → ${(e.head ?? '').slice(0, 140)}`);
  const denied = tools.filter((t) => t.denied);
  out.push(`- tool calls denied by user: ${denied.length}`);
  for (const d of denied) out.push(`  - turn ${d.turn} · ${d.name} · ${d.summary.slice(0, 120)}`);

  out.push('');
  out.push('## Prompts with possible correction/repeat signals (verify by reading — heuristic only)');
  const flagged = turns.filter((t) => t.rawPrompt && !t.prompt.startsWith('[task-notification]') && CORRECTION_RE.test(stripNoise(t.rawPrompt)));
  if (!flagged.length) out.push('- none');
  for (const t of flagged) out.push(`- turn ${t.idx}: ${t.prompt.slice(0, 200)}`);

  out.push('');
  out.push('## Subagents');
  if (!subs.length) out.push('- none');
  for (const s of subs.sort((a, b) => (b.usage.weighted ?? 0) - (a.usage.weighted ?? 0))) {
    out.push(`- ${s.meta.agentType ?? '?'} · "${s.meta.description ?? s.file}" · calls ${s.calls} · tools ${s.toolCount} · max ctx ${kTok(s.maxCtx)} · output ${fmt(s.usage.output ?? 0)} · weighted ${fmt(s.usage.weighted ?? 0)}`);
  }

  console.log(out.join('\n'));
}

function printTurn(sessionFile, n) {
  const { turns } = parse(readJsonl(sessionFile));
  const t = turns.find((x) => x.idx === n);
  if (!t) die(`turn ${n} not found (1..${turns.length})`);
  const out = [];
  out.push(`# Turn ${n} · ${hhmm(t.ts)}`);
  out.push(`prompt: ${stripNoise(t.rawPrompt ?? t.prompt).slice(0, 1500)}`);
  out.push('');
  out.push('## API calls');
  t.calls.forEach((c, i) => out.push(`- ${i + 1}. ${hhmm(c.ts)} ctx ${kTok(c.u.context)} · write ${fmt(c.u.cacheWrite)} · read ${fmt(c.u.cacheRead)} · out ${fmt(c.u.output)} · weighted ${fmt(c.u.weighted)}${c.gapMin > 5 ? ` · gap ${c.gapMin.toFixed(0)} min` : ''}`));
  out.push('');
  out.push('## Tool calls');
  for (const x of t.tools) {
    out.push(`- ${x.name}${x.isError ? ' [ERROR]' : ''}${x.denied ? ' [DENIED]' : ''} · ${fmt(x.chars)} chars · ${x.summary}`);
    if (x.head) out.push(`  ↳ ${x.head.slice(0, 200)}`);
  }
  console.log(out.join('\n'));
}

const args = process.argv.slice(2);
if (args[0] === '--find') {
  if (!args[1]) die('usage: --find <marker>');
  console.log(findByMarker(args[1]).join('\n') || '(no match)');
} else {
  const sessionId = args[0];
  if (!sessionId) die('usage: analyze-transcript.mjs <sessionId> [--turn N] | --find <marker>');
  const file = findSessionFile(sessionId);
  if (!file) die(`no transcript named ${sessionId}.jsonl under ${PROJECTS_DIR}`);
  const turnIdx = args.indexOf('--turn');
  if (turnIdx >= 0) printTurn(file, Number(args[turnIdx + 1]));
  else printSummary(file);
}
