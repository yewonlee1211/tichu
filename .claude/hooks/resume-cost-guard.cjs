// UserPromptSubmit hook: guard against resuming a large, cache-expired session by accident.
//
// The prompt cache TTL is 1h. A prompt sent after a longer idle gap rewrites the whole
// context at ×2 input cost before anything else happens. A 2026-12-02 /session-review
// measured ~20% of a session's cost on this. On the first such prompt this hook blocks
// once and shows the estimated cost. Re-sending within RESEND_WINDOW_MS goes through.
//
// Wired from .claude/settings.json; reads the hook input JSON on stdin.

const fs = require('fs');
const os = require('os');
const path = require('path');

const IDLE_THRESHOLD_MIN = 55;
const CONTEXT_THRESHOLD = 150_000;
const RESEND_WINDOW_MS = 10 * 60 * 1000;
const TAIL_BYTES = 4 * 1024 * 1024;

function readTail(file) {
  const { size } = fs.statSync(file);
  const start = Math.max(0, size - TAIL_BYTES);
  const fd = fs.openSync(file, 'r');
  try {
    const buf = Buffer.alloc(size - start);
    fs.readSync(fd, buf, 0, buf.length, start);
    return buf.toString('utf8');
  } finally {
    fs.closeSync(fd);
  }
}

// Last real API call (timestamp + context size), or null if a compaction happened after it.
function lastCall(transcriptPath) {
  const lines = readTail(transcriptPath).split('\n').reverse();
  for (const line of lines) {
    let rec;
    try {
      rec = JSON.parse(line);
    } catch {
      continue; // first line of the tail may be cut mid-record
    }
    if (rec.type === 'system' && rec.subtype === 'compact_boundary') return null;
    const m = rec.type === 'assistant' && !rec.isSidechain ? rec.message : null;
    if (!m || !m.usage || m.model === '<synthetic>') continue;
    const u = m.usage;
    return {
      ts: Date.parse(rec.timestamp),
      context: (u.input_tokens || 0) + (u.cache_read_input_tokens || 0) + (u.cache_creation_input_tokens || 0),
    };
  }
  return null;
}

function main(input) {
  if ((input.prompt || '').trim().startsWith('/')) return; // /compact, /clear, skills: let through
  if (!input.transcript_path || !fs.existsSync(input.transcript_path)) return;

  const call = lastCall(input.transcript_path);
  if (!call || Number.isNaN(call.ts)) return;
  const idleMin = (Date.now() - call.ts) / 60000;
  if (idleMin < IDLE_THRESHOLD_MIN || call.context < CONTEXT_THRESHOLD) return;

  const stateFile = path.join(os.tmpdir(), `claude-resume-guard-${input.session_id || 'default'}.json`);
  try {
    const { blockedAt } = JSON.parse(fs.readFileSync(stateFile, 'utf8'));
    if (Date.now() - blockedAt < RESEND_WINDOW_MS) {
      fs.unlinkSync(stateFile);
      return; // second send within the window: user chose to continue
    }
  } catch {
    // no prior block
  }
  fs.writeFileSync(stateFile, JSON.stringify({ blockedAt: Date.now() }));

  const k = Math.round(call.context / 1000);
  const hours = idleMin >= 120 ? `${(idleMin / 60).toFixed(1)}시간` : `${Math.round(idleMin)}분`;
  const reason = [
    `[resume-cost-guard] 마지막 응답 후 ${hours}이 지나 프롬프트 캐시(1시간)가 만료됐어요.`,
    `지금 보내면 컨텍스트 약 ${k}k 토큰을 다시 써야 해요 (입력 토큰 환산 약 ${k * 2}k).`,
    '- 비용을 아끼려면: 새 세션을 열고 세션 파일(.claude/worklog/sessions/<slug>.md)을 기준으로 이어가세요.',
    '- 그대로 진행하려면: 10분 안에 같은 메시지를 다시 보내세요.',
  ].join('\n');
  process.stdout.write(JSON.stringify({ decision: 'block', reason }));
}

let data = '';
process.stdin.on('data', (c) => (data += c));
process.stdin.on('end', () => {
  try {
    main(JSON.parse(data));
  } catch {
    // never block a prompt because the guard itself failed
  }
  process.exit(0);
});
