import assert from 'node:assert/strict';
import test from 'node:test';
import { formatRecallResults } from './memory-hub-hook.mjs';

test('formatRecallResults handles empty results', () => {
  assert.equal(formatRecallResults([]), 'Memory Hub recall: no close matches.');
});

test('formatRecallResults formats category-aware provenance across all five categories', () => {
  const firstBatch = formatRecallResults([
    {
      category: 'agent',
      id: 'a4f91c2b8e01',
      score: 0.91,
      document: 'Prefer Authentik forward auth for dashboard routes.',
      metadata: {
        memory_kind: 'decision',
        source: 'codex-hook',
        created_by: 'codex',
        recorded_at: '2026-12-09T12:00:00Z',
        supersedes_id: '8c20b199a044',
      },
    },
    {
      category: 'emails',
      id: 'em01',
      document: 'Invoice attached for renewal.',
      metadata: {
        sender: 'billing@example.com',
        source: 'email',
        recorded_at: '2026-12-01T08:00:00Z',
      },
    },
    {
      category: 'obsidian',
      id: 'ob01',
      document: 'Reverse proxy auth header notes.',
      metadata: {
        memory_kind: 'note',
        file_path: 'vault/architecture/auth-notes.md',
        source: 'obsidian',
        recorded_at: '2026-11-28T09:15:00Z',
      },
    },
  ]);

  const secondBatch = formatRecallResults([
    {
      category: 'documents',
      id: 'doc01',
      document: 'Network topology reference.',
      metadata: {
        file_path: '/ingest/docs/network-topology.pdf',
        source: 'onedrive',
        recorded_at: 1731542400,
      },
    },
    {
      category: 'code',
      id: 'cd01',
      document: 'Gateway lifecycle endpoint implementation.',
      metadata: {
        repo: 'sgerner/memory-hub',
        path: 'agent-gateway/main.py',
        source: 'code',
        recorded_at: '2026-12-05T10:00:00Z',
      },
    },
    {
      category: 'code',
      id: 'cd02',
      summary: 'Compact gateway recall summary.',
    },
  ]);

  const firstLines = firstBatch.split('\n');
  assert.equal(firstLines.length, 5);
  assert.match(
    firstLines[1],
    /^1\. \[agent\/decision#a4f91c2b8e01 source=codex-hook by=codex date=2026-12-09 supersedes=#8c20b1\]/
  );
  assert.match(firstLines[2], /^2\. \[emails\/memory#em01 from=billing@example\.com date=2026-12-01\]/);
  assert.ok(!firstLines[2].includes('source=email'));
  assert.match(firstLines[3], /^3\. \[obsidian\/note#ob01 file=vault\/architecture\/auth-notes\.md date=2026-11-28\]/);
  assert.ok(!firstLines[3].includes('source=obsidian'));

  const secondLines = secondBatch.split('\n');
  assert.equal(secondLines.length, 5);
  assert.match(secondLines[1], /^1\. \[documents\/memory#doc01 file=\/ingest\/docs\/network-topology\.pdf source=onedrive date=2024-11-14\]/);
  assert.match(secondLines[2], /^2\. \[code\/memory#cd01 repo=sgerner\/memory-hub:agent-gateway\/main\.py date=2026-12-05\]/);
  assert.equal(secondLines[3], '3. [code/memory#cd02] Compact gateway recall summary.');
});

test('formatRecallResults omits empty/duplicate values, ignores invalid dates, and clips long paths', () => {
  const output = formatRecallResults([
    {
      category: 'agent',
      id: 'empty1',
      document: 'Minimal record.',
      metadata: {
        source: 'codex',
        created_by: 'codex',
        recorded_at: 'not-a-timestamp',
        supersedes_id: '',
        file_path: null,
      },
    },
    {
      category: 'obsidian',
      id: 'long1',
      document: 'Deeply nested vault note.',
      metadata: {
        file_path: '/mnt/vault/areas/infrastructure/security/authentication/forward-auth/authentik-headers-and-cookies-reference.md',
        sender: 'very-long-sender-address-that-should-be-clipped@subdomain.example.org',
      },
    },
  ]);

  const lines = output.split('\n');
  assert.match(lines[1], /^1\. \[agent\/memory#empty1 source=codex\] Minimal record\.$/);
  assert.ok(!lines[1].includes('by=codex'));
  assert.ok(!lines[1].includes('date='));
  assert.ok(!lines[1].includes('supersedes='));

  const headerMatch = lines[2].match(/^2\. \[([^\]]+)\]/);
  assert.ok(headerMatch);
  assert.ok(headerMatch[1].length <= 190, `expected bounded header, got ${headerMatch[1].length}`);
  assert.ok(headerMatch[1].includes('file=…'));
});
