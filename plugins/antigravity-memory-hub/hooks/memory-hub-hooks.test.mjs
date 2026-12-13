import assert from 'node:assert/strict';
import test from 'node:test';
import { recallSummary } from './memory-hub-hooks.mjs';
import { formatRecallResults } from '../../memory-hub/hooks/memory-hub-hook.mjs';

test('recallSummary handles empty results', () => {
  assert.equal(recallSummary([]), 'Memory Hub recall: no close matches.');
});

test('recallSummary matches Codex hook provenance formatting across all five categories', () => {
  const batchOne = [
    {
      category: 'agent',
      id: 'a4f91c2b8e01',
      score: 0.91,
      document: 'Prefer Authentik forward auth for dashboard routes.',
      metadata: {
        memory_kind: 'decision',
        source: 'antigravity-hook',
        created_by: 'antigravity',
        recorded_at: '2026-12-09T12:00:00Z',
        supersedes_id: '#8c20b199a044',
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
      },
    },
  ];

  const batchTwo = [
    {
      category: 'documents',
      id: 'doc01',
      document: 'Network topology reference.',
      metadata: {
        file_path: '/ingest/docs/network-topology.pdf',
        source: 'onedrive',
      },
    },
    {
      category: 'code',
      id: 'cd01',
      document: 'Gateway lifecycle endpoint implementation.',
      metadata: {
        repo: 'sgerner/memory-hub',
        path: 'agent-gateway/main.py',
        recorded_at: 'invalid-date',
      },
    },
  ];

  const antigravityOne = recallSummary(batchOne);
  const codexOne = formatRecallResults(batchOne);
  assert.equal(antigravityOne, codexOne);
  assert.ok(antigravityOne.includes('supersedes=#8c20b1'));
  assert.ok(!antigravityOne.includes('supersedes=##'));

  const antigravityTwo = recallSummary(batchTwo);
  const codexTwo = formatRecallResults(batchTwo);
  assert.equal(antigravityTwo, codexTwo);
  assert.ok(!antigravityTwo.includes('date=invalid'));
});

test('recallSummary clips long metadata values and handles missing metadata safely', () => {
  const output = recallSummary([
    {
      category: 'documents',
      id: 'doc-long',
      document: 'Long path test.',
      metadata: {
        file_path: '/mnt/storage/documents/2026/architecture/deeply/nested/folder/security-review-final-v3.pdf',
        created_by: 'a-very-long-automated-ingestion-service-agent-identifier',
        recorded_at: 'not-a-date',
      },
    },
    {
      category: 'agent',
      id: 'bare',
      document: 'No metadata record.',
    },
  ]);

  const lines = output.split('\n');
  assert.ok(lines[1].includes('file=…'));
  assert.ok(lines[1].includes('by='));
  assert.ok(!lines[1].includes('date='));
  assert.equal(lines[2], '2. [agent/memory#bare] No metadata record.');
});
