#!/usr/bin/env node
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { fileURLToPath } from 'node:url';

const DEFAULT_GATEWAY_URL = 'http://127.0.0.1:3112';
const DEFAULT_AGENT = 'codex';
const DEFAULT_CATEGORIES = ['agent', 'emails', 'obsidian', 'documents', 'code'];
const MAX_RECALL_RESULTS = 5;
const HOOK_SOURCE = 'codex-hook';

function inputFromStdin() {
  const raw = fs.readFileSync(0, 'utf8').trim();
  return raw ? JSON.parse(raw) : {};
}

function config() {
  return {
    baseUrl: (process.env.MEMORY_GATEWAY_URL || DEFAULT_GATEWAY_URL).replace(/\/+$/, ''),
    token: process.env.MEMORY_GATEWAY_TOKEN || '',
    adminToken: process.env.MEMORY_ADMIN_TOKEN || '',
    agent: process.env.MEMORY_AGENT_NAME || DEFAULT_AGENT,
    pluginData: process.env.PLUGIN_DATA || path.join(os.tmpdir(), 'memory-hub-plugin-data'),
  };
}

function sanitizeSegment(value) {
  return String(value || 'unknown').replace(/[^a-zA-Z0-9._-]/g, '_');
}

function clip(text, limit = 220) {
  const flattened = String(text || '').replace(/\s+/g, ' ').trim();
  if (!flattened) return '';
  if (flattened.length <= limit) return flattened;
  return `${flattened.slice(0, limit - 1)}…`;
}

function responsePreview(text) {
  const flattened = String(text || '').replace(/\s+/g, ' ').trim();
  return flattened.length > 300 ? `${flattened.slice(0, 299)}…` : flattened;
}

async function readJsonResponse(response, path) {
  const text = await response.text();
  const contentType = response.headers.get('content-type') || '';
  if (!response.ok) {
    throw new Error(
      `Gateway ${response.status} ${response.statusText}${text ? `: ${responsePreview(text)}` : ''}`
    );
  }

  if (!text) {
    return {};
  }

  if (!contentType.includes('application/json')) {
    throw new Error(
      `Gateway ${path} returned ${contentType || 'unknown content type'} instead of JSON: ${responsePreview(text)}`
    );
  }

  try {
    return JSON.parse(text);
  } catch (error) {
    throw new Error(`Gateway ${path} returned invalid JSON: ${error.message}. Body: ${responsePreview(text)}`);
  }
}

function turnFile(pluginData, turnId) {
  return path.join(pluginData, 'turns', `${sanitizeSegment(turnId)}.json`);
}

async function ensureDir(filePath) {
  await fs.promises.mkdir(path.dirname(filePath), { recursive: true });
}

async function saveTurn(pluginData, turnId, payload) {
  const filePath = turnFile(pluginData, turnId);
  await ensureDir(filePath);
  await fs.promises.writeFile(filePath, JSON.stringify(payload, null, 2), 'utf8');
}

async function loadTurn(pluginData, turnId) {
  const filePath = turnFile(pluginData, turnId);
  try {
    const raw = await fs.promises.readFile(filePath, 'utf8');
    return JSON.parse(raw);
  } catch {
    return null;
  }
}

async function deleteTurn(pluginData, turnId) {
  const filePath = turnFile(pluginData, turnId);
  try {
    await fs.promises.unlink(filePath);
  } catch {
    // ignore missing files
  }
}

async function gatewayRequest(pathname, { method = 'GET', body, auth = true, admin = false, timeoutMs = 4000 } = {}) {
  const { baseUrl, token, adminToken } = config();
  const authToken = auth ? (admin ? adminToken || token : token) : '';
  if (auth && !authToken) {
    throw new Error('Memory Hub gateway token is unavailable');
  }

  const candidates = [baseUrl];
  try {
    const hostname = new URL(baseUrl).hostname;
    if (hostname && hostname !== '127.0.0.1' && hostname !== 'localhost') {
      candidates.push(DEFAULT_GATEWAY_URL);
    }
  } catch {
    candidates.push(DEFAULT_GATEWAY_URL);
  }

  let lastError;
  for (const candidate of candidates) {
    const controller = new AbortController();
    const timeout = setTimeout(() => controller.abort(), timeoutMs);
    try {
      const response = await fetch(`${candidate}${pathname}`, {
        method,
        headers: {
          ...(auth ? { Authorization: `Bearer ${authToken}` } : {}),
          ...(body ? { 'Content-Type': 'application/json' } : {}),
          Accept: 'application/json',
        },
        body: body ? JSON.stringify(body) : undefined,
        signal: controller.signal,
      });
      return await readJsonResponse(response, pathname);
    } catch (error) {
      lastError = error;
      const cause = error?.cause?.code || error?.code || error?.name || '';
      if (!['EAI_AGAIN', 'ENOTFOUND', 'ECONNREFUSED', 'ECONNRESET', 'ETIMEDOUT', 'AbortError'].includes(cause)) {
        throw error;
      }
    } finally {
      clearTimeout(timeout);
    }
  }

  throw lastError || new Error('Gateway request failed');
}

const CATEGORY_SOURCE_ALIASES = {
  agent: new Set(['agent']),
  emails: new Set(['email', 'emails']),
  obsidian: new Set(['obsidian']),
  documents: new Set(['document', 'documents']),
  code: new Set(['code']),
};

function cleanMetaValue(value) {
  if (typeof value === 'string') {
    return value.replace(/\s+/g, ' ').trim();
  }
  if (typeof value === 'number' && Number.isFinite(value)) {
    return String(value);
  }
  return '';
}

function clipPath(value, limit = 44) {
  const raw = cleanMetaValue(value).replace(/\\/g, '/');
  if (!raw) return '';
  if (limit <= 1 || raw.length <= limit) return raw;

  const segments = raw.split('/').filter(Boolean);
  if (segments.length <= 1) {
    return `${raw.slice(0, limit - 1)}…`;
  }

  let tail = segments[segments.length - 1];
  for (let i = segments.length - 2; i >= 0; i -= 1) {
    const candidate = `${segments[i]}/${tail}`;
    if (candidate.length + 2 > limit) {
      break;
    }
    tail = candidate;
  }

  if (tail.length + 2 <= limit) {
    return `…/${tail}`;
  }
  return `…${raw.slice(-(limit - 1))}`;
}

function shortIsoDate(value) {
  if (value === null || value === undefined || value === '' || typeof value === 'boolean') {
    return '';
  }
  const asNumber = Number(value);
  let date;
  if (Number.isFinite(asNumber) && String(value).trim() !== '') {
    const millis = Math.abs(asNumber) >= 1e12 ? asNumber : asNumber * 1000;
    date = new Date(millis);
  } else {
    date = new Date(String(value));
  }
  if (Number.isNaN(date.valueOf())) {
    return '';
  }
  return date.toISOString().slice(0, 10);
}

function formatRepoRef(repoRaw, pathRaw) {
  const repo = clip(repoRaw, 36);
  if (!repo) return '';
  const relPath = cleanMetaValue(pathRaw).replace(/^\/+/, '');
  if (!relPath) return repo;
  const clippedPath = clipPath(relPath, Math.max(18, 44 - Math.min(repo.length, 22)));
  return `${repo}:${clippedPath}`;
}

function formatRecallProvenance(result) {
  const metadata = result?.metadata || {};
  const category = cleanMetaValue(result?.category).toLowerCase() || 'agent';
  const tokens = [];
  const seenTokens = new Set();
  const seenOrigins = new Set();

  const pushToken = (token) => {
    const normalized = String(token || '').trim();
    if (!normalized) return;
    const key = normalized.toLowerCase();
    if (seenTokens.has(key)) return;
    seenTokens.add(key);
    tokens.push(normalized);
  };

  const repo = cleanMetaValue(metadata.repo);
  const repoPath = cleanMetaValue(metadata.path);
  const filePath = cleanMetaValue(metadata.file_path);
  const sender = cleanMetaValue(metadata.sender);
  const source = cleanMetaValue(metadata.source || metadata.plugin);
  const createdBy = cleanMetaValue(metadata.created_by);

  let hasSpecificLocator = false;

  if (category === 'code') {
    if (repo) {
      hasSpecificLocator = true;
      seenOrigins.add(repo.toLowerCase());
      pushToken(`repo=${formatRepoRef(repo, repoPath)}`);
    } else if (filePath) {
      hasSpecificLocator = true;
      pushToken(`file=${clipPath(filePath, 44)}`);
    } else if (repoPath) {
      hasSpecificLocator = true;
      pushToken(`file=${clipPath(repoPath, 44)}`);
    }
  } else if (category === 'emails') {
    if (sender) {
      hasSpecificLocator = true;
      seenOrigins.add(sender.toLowerCase());
      pushToken(`from=${clip(sender, 36)}`);
    }
  } else if (category === 'obsidian' || category === 'documents') {
    if (filePath) {
      hasSpecificLocator = true;
      pushToken(`file=${clipPath(filePath, 44)}`);
    }
  } else {
    if (repo) {
      hasSpecificLocator = true;
      seenOrigins.add(repo.toLowerCase());
      pushToken(`repo=${formatRepoRef(repo, repoPath)}`);
    }
    if (filePath) {
      hasSpecificLocator = true;
      pushToken(`file=${clipPath(filePath, 44)}`);
    }
    if (sender) {
      hasSpecificLocator = true;
      seenOrigins.add(sender.toLowerCase());
      pushToken(`from=${clip(sender, 36)}`);
    }
  }

  const redundantSource = hasSpecificLocator && CATEGORY_SOURCE_ALIASES[category]?.has(source.toLowerCase());
  if (source && !seenOrigins.has(source.toLowerCase()) && !redundantSource) {
    seenOrigins.add(source.toLowerCase());
    pushToken(`source=${clip(source, 28)}`);
  }

  if (createdBy && !seenOrigins.has(createdBy.toLowerCase())) {
    seenOrigins.add(createdBy.toLowerCase());
    pushToken(`by=${clip(createdBy, 28)}`);
  }

  const recordedDate = shortIsoDate(metadata.recorded_at);
  if (recordedDate) {
    pushToken(`date=${recordedDate}`);
  }

  const supersedes = cleanMetaValue(metadata.supersedes_id).replace(/^#+/, '');
  if (supersedes) {
    pushToken(`supersedes=#${supersedes.slice(0, 6)}`);
  }

  return clip(tokens.join(' '), 160);
}

export function formatRecallResults(results = []) {
  if (!results.length) {
    return 'Memory Hub recall: no close matches.';
  }

  const lines = ['Memory Hub recall (use only if relevant):'];
  for (const [index, result] of results.slice(0, MAX_RECALL_RESULTS).entries()) {
    const metadata = result?.metadata || {};
    const kind = cleanMetaValue(metadata.memory_kind || metadata.kind) || 'memory';
    const category = cleanMetaValue(result?.category) || 'agent';
    const id = result?.id ? `#${result.id}` : '';
    const score = typeof result?.score === 'number' ? ` (${result.score.toFixed(2)})` : '';
    const title = metadata.enrichment_title || metadata.title || '';
    const summary = metadata.enrichment_summary || metadata.summary || '';
    const content = title && summary ? `${title}: ${summary}` : title || summary || result?.document || '';
    const why = metadata.agent_value || metadata.future_use || metadata.reason || '';
    const provenance = formatRecallProvenance(result);
    const provenanceText = provenance ? ` ${provenance}` : '';
    const whyText = why ? ` | use: ${clip(why, 120)}` : '';
    lines.push(`${index + 1}. [${category}/${kind}${id}${provenanceText}] ${clip(content, 260)}${whyText}${score}`);
  }
  lines.push('Fetch full details only when needed with memory_get(category, memoryId).');
  return lines.join('\n');
}

function normalizeForClassification(value) {
  return String(value || '')
    .toLowerCase()
    .replace(/[`*_~>#"'()[\]{},.!?:;]/g, ' ')
    .replace(/\s+/g, ' ')
    .trim();
}

function wordCount(value) {
  const words = normalizeForClassification(value).match(/[a-z0-9][a-z0-9_-]*/g);
  return words ? words.length : 0;
}

function isLowInformationPrompt(prompt) {
  const normalized = normalizeForClassification(prompt);
  if (!normalized) return true;
  if (wordCount(normalized) > 6) return false;

  return /^(?:y|yes|yes please|yeah|yeah please|yep|yep please|no|nope|nah|no thanks|ok|okay|k|sure|sounds good|sounds right|that works|sgtm|thanks|thank you|continue|go ahead|go for it|do it|proceed|please do|ship it|looks good|lgtm|run it|try it|retry|again|same|confirm|confirmed|commit|commit and push)$/.test(
    normalized
  );
}

function isTransientOperationalPrompt(prompt) {
  const normalized = normalizeForClassification(prompt);
  if (!normalized) return true;

  const commandPatterns = [
    /^(?:run|rerun|execute|try)\\s+(?:the\\s+)?(?:tests?|checks?|build|lint|formatter|format|typecheck|ci)\\b/,
    /^(?:npm|pnpm|yarn|bun|make|just|pytest|ruff|black|cargo|go|docker|docker compose)\\s+\\S+/,
    /^git\\s+(?:add|commit|push|pull|fetch|merge|rebase|checkout|switch|status|log|diff|stash|reset|amend|tag)\\b/,
    /^(?:please\\s+)?(?:commit|push)\\b(?:\\s+(?:the\\s+)?changes|\\s+to\\s+(?:origin|main|master|upstream)|\\s+the\\s+branch)?\\b/,
    /^(?:please\\s+)?commit\\s+and\\s+push\\b/,
  ];
  if (commandPatterns.some((pattern) => pattern.test(normalized))) {
    return true;
  }

  const logLikePatterns = [
    /\\b(?:build|test|lint|typecheck|ci|workflow|job)\\s+(?:failed|passed|errored|timed out|is failing|is passing)\\b/,
    /\\b(?:exit code|stack trace|traceback|exception|error log|command output)\\b/,
  ];
  return logLikePatterns.some((pattern) => pattern.test(normalized)) && wordCount(normalized) < 20;
}

function shouldSkipRecall(prompt) {
  const promptText = String(prompt || '').trim();
  if (!promptText) return true;
  return isLowInformationPrompt(promptText) || isTransientOperationalPrompt(promptText);
}

function durableTurnMemory(prompt, assistantMessage) {
  const promptText = String(prompt || '').trim();
  const assistantText = String(assistantMessage || '').trim();
  const combined = normalizeForClassification(`${promptText} ${assistantText}`);
  if (!combined || wordCount(combined) < 18) {
    return null;
  }

  const durableSignals = [
    /\b(?:decided|decision|confirmed|preference|convention|policy|must|should|avoid|always|never)\b/,
    /\b(?:implemented|fixed|changed|added|removed|renamed|migrated|optimized|refactored)\b/,
    /\b(?:root cause|bug|regression|schema|contract|api|workflow|procedure|gotcha|pitfall)\b/,
    /\b(?:future agents?|durable|remember|store|recall|cross-session)\b/,
  ];
  if (!durableSignals.some((pattern) => pattern.test(combined))) {
    return null;
  }

  const kind = /\b(?:decided|decision|preference|convention|policy|must|should|avoid|always|never)\b/.test(combined)
    ? 'decision'
    : /\b(?:workflow|procedure|steps?|how to|runbook)\b/.test(combined)
      ? 'procedure'
      : /\b(?:root cause|bug|regression|fixed|implemented|changed|added|removed|optimized)\b/.test(combined)
        ? 'fact'
        : 'episode';

  const importance = kind === 'decision' || kind === 'procedure' ? 0.75 : kind === 'fact' ? 0.65 : 0.45;
  const title = clip(promptText || assistantText, 90);
  const outcome = clip(assistantText || promptText, 900);
  const goal = clip(promptText || '(not available)', 500);
  const agentValue =
    kind === 'decision'
      ? 'Preserves a decision or convention future agents should follow.'
      : kind === 'procedure'
        ? 'Preserves a repeatable workflow future agents can reuse.'
        : 'Preserves a completed change, bug, or project fact future agents may need.';

  return {
    content: [
      `Agent durable ${kind}`,
      `User goal: ${goal}`,
      `Outcome: ${outcome || '(not available)'}`,
      `Future agent value: ${agentValue}`,
    ].join('\n'),
    kind,
    importance,
    title,
    summary: `${goal}${outcome && outcome !== goal ? ` -> ${outcome}` : ''}`,
    agentValue,
  };
}

async function recallForPrompt(prompt) {
  if (shouldSkipRecall(prompt)) {
    return [];
  }

  const body = {
    query: prompt,
    categories: DEFAULT_CATEGORIES,
    limit: 5,
    include_inactive: false,
    recency_decay: 365,
  };

  const recall = await gatewayRequest('/v1/recall', {
    method: 'POST',
    body,
  });
  const results = recall?.results || [];
  if (results.length) {
    return results;
  }

  const agentRecall = await gatewayRequest('/v1/recall', {
    method: 'POST',
    body: { ...body, categories: ['agent'], recency_decay: null },
  });
  return agentRecall?.results || [];
}

async function sessionStart(input) {
  try {
    const queue = await gatewayRequest('/v1/queue-status');
    const totals = queue?.totals || {};
    const embedding = Number(totals.embedding_pending ?? 0);
    const enrichment = Number(totals.enrichment_pending ?? 0);
    return {
      continue: true,
      hookSpecificOutput: {
        hookEventName: 'SessionStart',
        additionalContext:
          `Memory Hub queue: ${embedding} embedding pending, ${enrichment} enrichment pending. ` +
          'Use recall before answering, and store durable facts only after confirmation.',
      },
    };
  } catch {
    return { continue: true };
  }
}

async function userPromptSubmit(input) {
  const { pluginData, agent } = config();
  const prompt = String(input?.prompt || '').trim();
  const turnId = String(input?.turn_id || input?.session_id || '');

  if (turnId) {
    await saveTurn(pluginData, turnId, {
      prompt,
      session_id: input?.session_id || null,
      cwd: input?.cwd || null,
      created_at: new Date().toISOString(),
    });
  }

  if (!prompt) {
    return { continue: true };
  }

  try {
    const results = await recallForPrompt(prompt);
    if (!results.length) {
      return { continue: true };
    }

    return {
      continue: true,
      hookSpecificOutput: {
        hookEventName: 'UserPromptSubmit',
        additionalContext:
          `${formatRecallResults(results)}\n` +
          `Memory Hub agent: ${agent}. Store confirmed durable facts after they are established.`,
      },
    };
  } catch {
    return { continue: true };
  }
}

async function stop(input) {
  const { pluginData, agent } = config();
  const turnId = String(input?.turn_id || '');
  const lastAssistantMessage = String(input?.last_assistant_message || '').trim();

  try {
    const saved = turnId ? await loadTurn(pluginData, turnId) : null;
    const prompt = String(saved?.prompt || '').trim();

    const memory = durableTurnMemory(prompt, lastAssistantMessage);
    if (memory) {
      await gatewayRequest('/v1/memories', {
        method: 'POST',
        body: {
          content: memory.content,
          category: 'agent',
          kind: memory.kind,
          importance: memory.importance,
          confidence: 0.75,
          retention: 'normal',
          source_agent: agent,
          metadata: {
            source: HOOK_SOURCE,
            hook_event: 'Stop',
            session_id: input?.session_id || null,
            turn_id: turnId || null,
            title: memory.title,
            summary: memory.summary,
            agent_value: memory.agentValue,
            prompt_excerpt: clip(prompt, 240),
            assistant_excerpt: clip(lastAssistantMessage, 240),
          },
        },
      });
    }
  } catch {
    // keep Codex moving even if the summary store fails
  } finally {
    if (turnId) {
      await deleteTurn(pluginData, turnId);
    }
  }

  return { continue: true };
}

async function main() {
  const input = inputFromStdin();
  const eventName = String(input?.hook_event_name || process.argv[2] || '').trim();

  let output = { continue: true };
  switch (eventName) {
    case 'SessionStart':
      output = await sessionStart(input);
      break;
    case 'UserPromptSubmit':
      output = await userPromptSubmit(input);
      break;
    case 'Stop':
      output = await stop(input);
      break;
    default:
      output = { continue: true };
      break;
  }

  process.stdout.write(JSON.stringify(output));
}

const isMain = Boolean(process.argv[1]) && path.resolve(process.argv[1]) === fileURLToPath(import.meta.url);
if (isMain) {
  main().catch((error) => {
    console.error(error?.stack || error?.message || String(error));
    process.stdout.write(JSON.stringify({ continue: true }));
  });
}
