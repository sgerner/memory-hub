import assert from 'node:assert/strict';
import test from 'node:test';
import { clipPath, clipText, formatMemoryDate, formatProvenance, provenanceTokens } from './provenance.ts';

test('formats agent memory with kind, source, creator, and supersedes reference', () => {
	const result = formatProvenance({
		category: 'agent',
		metadata: {
			memory_kind: 'decision',
			source: 'codex-hook',
			created_by: 'codex',
			supersedes_id: '8c20b199a044',
			lifecycle_status: 'active'
		}
	});

	assert.equal(result, 'decision · source: codex-hook · by: codex · supersedes: #8c20b1');
});

test('formats obsidian note and suppresses redundant obsidian source when file_path exists', () => {
	const result = formatProvenance({
		category: 'obsidian',
		metadata: {
			memory_kind: 'note',
			source: 'obsidian',
			file_path: 'vault/architecture/auth-notes.md'
		}
	});

	assert.equal(result, 'note · file: vault/architecture/auth-notes.md');
});

test('formats documents memory with file_path and non-redundant source', () => {
	const result = formatProvenance({
		category: 'documents',
		metadata: {
			file_path: '/ingest/docs/2026/network-topology.pdf',
			source: 'onedrive'
		}
	});

	assert.equal(result, 'file: /ingest/docs/2026/network-topology.pdf · source: onedrive');
});

test('formats emails memory with sender and omits redundant email source', () => {
	const result = formatProvenance({
		category: 'emails',
		metadata: {
			sender: 'Alice Example <alice@example.com>',
			source: 'email'
		}
	});

	assert.equal(result, 'from: Alice Example <alice@example.com>');
});

test('formats code memory with repo and path combined', () => {
	const result = formatProvenance({
		category: 'code',
		metadata: {
			repo: 'sgerner/memory-hub',
			path: 'dashboard/src/routes/+page.svelte',
			source: 'code'
		}
	});

	assert.equal(result, 'repo: sgerner/memory-hub:…/src/routes/+page.svelte');
});

test('omits empty, null, undefined, and duplicate metadata values', () => {
	assert.equal(formatProvenance({ category: 'agent', metadata: {} }), '');
	assert.equal(formatProvenance({ category: 'agent', metadata: null }), '');

	const deduped = provenanceTokens({
		category: 'agent',
		metadata: {
			memory_kind: '  ',
			source: 'codex',
			created_by: 'codex',
			file_path: null,
			sender: '',
			supersedes_id: '   '
		}
	});

	assert.deepEqual(deduped, ['source: codex']);
});

test('clips long file_path, sender, and inactive audit reasons', () => {
	const longPath = '/mnt/user/documents/projects/2026/infrastructure/reverse-proxy/authentik-forward-auth-migration-guide.pdf';
	const clipped = clipPath(longPath, 44);
	assert.ok(clipped.length <= 44, `expected <= 44 chars, got ${clipped.length}: ${clipped}`);
	assert.ok(clipped.endsWith('authentik-forward-auth-migration-guide.pdf') || clipped.startsWith('…'));

	const longSender = 'Very Long Automated Notification Service <notifications-noreply@subdomain.example.org>';
	const longReason = 'Superseded by a newer architecture decision after migrating all internal services behind Authentik forward auth';
	const formatted = formatProvenance({
		category: 'emails',
		metadata: {
			sender: longSender,
			lifecycle_status: 'archived',
			modified_by: 'dashboard',
			archive_reason: longReason
		}
	});

	assert.ok(formatted.includes('from: '));
	assert.ok(formatted.includes('archived by dashboard: '));
	assert.ok(formatted.includes('…'));
	assert.ok(clipText(longReason, 64).length <= 64);
});

test('renders inactive audit fields for archived and forgotten memories only', () => {
	const active = formatProvenance({
		category: 'agent',
		metadata: {
			memory_kind: 'decision',
			source: 'dashboard',
			created_by: 'sgerner',
			lifecycle_status: 'active',
			modified_by: 'dashboard',
			archive_reason: 'Should not show on active'
		}
	});
	assert.equal(active, 'decision · source: dashboard · by: sgerner');

	const archived = formatProvenance({
		category: 'agent',
		metadata: {
			memory_kind: 'decision',
			source: 'dashboard',
			created_by: 'sgerner',
			lifecycle_status: 'archived',
			modified_by: 'dashboard',
			archive_reason: 'Superseded by Authentik decision'
		}
	});
	assert.equal(
		archived,
		'decision · source: dashboard · by: sgerner · archived by dashboard: Superseded by Authentik decision'
	);

	const forgotten = formatProvenance({
		category: 'agent',
		metadata: {
			memory_kind: 'fact',
			lifecycle_status: 'forgotten',
			modified_by: 'codex',
			forget_reason: 'Contains stale test token'
		}
	});
	assert.equal(forgotten, 'fact · forgotten by codex: Contains stale test token');
});

test('formatMemoryDate handles ISO strings, epoch seconds, and unparseable values safely', () => {
	assert.equal(
		formatMemoryDate({ metadata: { recorded_at: '2026-12-09T18:30:00Z' } }),
		'Dec 9, 2026'
	);
	assert.equal(
		formatMemoryDate({ metadata: { updated_at: 1731542400 } }),
		'Nov 14, 2024'
	);
	assert.equal(formatMemoryDate({ metadata: { recorded_at: 'not-a-date' } }), null);
	assert.equal(formatMemoryDate({ metadata: {} }), null);
});

test('emits both supersedes and superseded by tokens with cross-category prefix when needed', () => {
	const sameCategory = provenanceTokens({
		category: 'agent',
		metadata: {
			memory_kind: 'decision',
			source: 'opencode',
			supersedes_category: 'agent',
			supersedes_id: '4610',
			superseded_by_category: 'agent',
			superseded_by_id: '4905'
		}
	});
	assert.deepEqual(sameCategory, [
		'decision',
		'source: opencode',
		'supersedes: #4610',
		'superseded by: #4905'
	]);

	const crossCategory = provenanceTokens({
		category: 'documents',
		metadata: {
			supersedes_category: 'obsidian',
			supersedes_id: 'note-123456',
			superseded_by_category: 'agent',
			superseded_by_id: 'mem-987654'
		}
	});
	assert.deepEqual(crossCategory, [
		'supersedes: obsidian/#note-1',
		'superseded by: agent/#mem-98'
	]);
});

test('provenanceTokens includes compact related count when valid related_to entries exist and omits otherwise', () => {
	const synthesized = formatProvenance({
		category: 'agent',
		metadata: {
			memory_kind: 'synthesis',
			source: 'reflection_worker',
			related_to: '["mem-4102", "mem-4108", "mem-4115"]'
		}
	});
	assert.equal(synthesized, 'synthesis · source: reflection_worker · related: 3');

	const mixedValidAndInvalid = provenanceTokens({
		category: 'agent',
		metadata: {
			source: 'codex',
			related_to: ['mem-1', '../bad', 'emails/e-2', 'agent/mem-1']
		}
	});
	assert.deepEqual(mixedValidAndInvalid, ['source: codex', 'related: 2']);

	const onlyMalformed = provenanceTokens({
		category: 'agent',
		metadata: {
			source: 'codex',
			related_to: ['../bad', 'unknown/123', 'not valid']
		}
	});
	assert.deepEqual(onlyMalformed, ['source: codex']);

	const emptyRelated = provenanceTokens({
		category: 'agent',
		metadata: {
			source: 'codex',
			related_to: '[]'
		}
	});
	assert.deepEqual(emptyRelated, ['source: codex']);
});

test('uses repository as a fallback for repo and emits distinct clipped project tokens', () => {
	assert.equal(
		formatProvenance({
			category: 'code',
			metadata: {
				repository: 'sgerner/memory-hub',
				path: 'agent-gateway/main.py',
				source: 'code'
			}
		}),
		'repo: sgerner/memory-hub:agent-gateway/main.py'
	);

	assert.equal(
		formatProvenance({
			category: 'agent',
			metadata: {
				memory_kind: 'decision',
				project: 'memory-hub',
				source: 'codex-hook',
				created_by: 'codex'
			}
		}),
		'decision · project: memory-hub · source: codex-hook · by: codex'
	);

	assert.equal(
		formatProvenance({
			category: 'agent',
			metadata: {
				repository: 'sgerner/infra-core',
				project: 'memory-hub',
				source: 'codex-hook'
			}
		}),
		'repo: sgerner/infra-core · project: memory-hub · source: codex-hook'
	);

	const longProject = 'extremely-long-cross-project-workspace-identifier-2026';
	const tokens = provenanceTokens({
		category: 'agent',
		metadata: { project: longProject }
	});
	assert.equal(tokens.length, 1);
	assert.ok(tokens[0].startsWith('project: '));
	assert.ok(tokens[0].endsWith('…'));
	assert.ok(tokens[0].length <= 'project: '.length + 32);
});

test('omits project token when duplicating repo or trailing repo name and deduplicates source/by via seenOrigins', () => {
	assert.deepEqual(
		provenanceTokens({
			category: 'code',
			metadata: {
				repo: 'sgerner/memory-hub',
				project: 'memory-hub'
			}
		}),
		['repo: sgerner/memory-hub']
	);

	assert.deepEqual(
		provenanceTokens({
			category: 'agent',
			metadata: {
				repository: 'sgerner/memory-hub',
				project: 'Sgerner/Memory-Hub'
			}
		}),
		['repo: sgerner/memory-hub']
	);

	assert.deepEqual(
		provenanceTokens({
			category: 'agent',
			metadata: {
				project: 'memory-hub',
				source: 'memory-hub',
				created_by: 'Memory-Hub'
			}
		}),
		['project: memory-hub']
	);
});

test('provenanceTokens prefers top-level lifecycle_status and emits expired token', () => {
	assert.deepEqual(
		provenanceTokens({
			category: 'documents',
			lifecycle_status: 'expired',
			metadata: {
				file_path: 'reports/sprint.txt',
				lifecycle_status: 'active',
				retention: 'ephemeral'
			}
		}),
		['file: reports/sprint.txt', 'expired']
	);

	assert.equal(
		formatProvenance({
			category: 'agent',
			lifecycle_status: 'archived',
			metadata: {
				memory_kind: 'note',
				lifecycle_status: 'archived',
				retention: 'ephemeral',
				modified_by: 'operator',
				archive_reason: 'Closed'
			}
		}),
		'note · archived by operator: Closed'
	);

	assert.equal(
		formatProvenance({
			category: 'agent',
			lifecycle_status: 'forgotten',
			metadata: {
				memory_kind: 'note',
				lifecycle_status: 'forgotten',
				retention: 'ephemeral',
				modified_by: 'operator',
				forget_reason: 'Removed'
			}
		}),
		'note · forgotten by operator: Removed'
	);
});

test('provenanceTokens uses transition actors with modified_by fallback and emits active restore badges', () => {
	// Restore-then-patch attributes restore_reason to restored_by rather than modified_by
	assert.equal(
		formatProvenance({
			category: 'agent',
			metadata: {
				memory_kind: 'decision',
				lifecycle_status: 'active',
				created_by: 'codex',
				restored_by: 'alice',
				modified_by: 'bob',
				archive_reason: 'Older archive reason',
				restore_reason: 'Still needed'
			}
		}),
		'decision · by: codex · restored by alice: Still needed'
	);

	// Legacy active restore without restored_by falls back to modified_by
	assert.equal(
		formatProvenance({
			category: 'agent',
			metadata: {
				lifecycle_status: 'active',
				modified_by: 'dashboard',
				restore_reason: 'Restored after confirming rotation support'
			}
		}),
		'restored by dashboard: Restored after confirming rotation support'
	);

	// Active restore with reason only omits actor
	assert.equal(
		formatProvenance({
			category: 'agent',
			metadata: {
				lifecycle_status: 'active',
				restore_reason: 'Re-enabled for audit'
			}
		}),
		'restored: Re-enabled for audit'
	);

	// Archive-then-patch attributes archive_reason to archived_by rather than modified_by
	assert.equal(
		formatProvenance({
			category: 'agent',
			metadata: {
				memory_kind: 'decision',
				lifecycle_status: 'archived',
				archived_by: 'alice',
				modified_by: 'bob',
				archive_reason: 'Replaced by v2'
			}
		}),
		'decision · archived by alice: Replaced by v2'
	);

	// Forget-then-patch attributes forget_reason to forgotten_by rather than modified_by
	assert.equal(
		formatProvenance({
			category: 'agent',
			metadata: {
				memory_kind: 'fact',
				lifecycle_status: 'forgotten',
				forgotten_by: 'alice',
				modified_by: 'bob',
				forget_reason: 'Leaked token'
			}
		}),
		'fact · forgotten by alice: Leaked token'
	);

	// Archive without reason still prefers archived_by over modified_by
	assert.deepEqual(
		provenanceTokens({
			category: 'agent',
			metadata: {
				lifecycle_status: 'archived',
				archived_by: 'alice',
				modified_by: 'bob'
			}
		}),
		['archived by alice']
	);
});

test('does not attribute a derived superseded status to the last editor', () => {
	const tokens = provenanceTokens({
		category: 'agent',
		lifecycle_status: 'superseded',
		metadata: { modified_by: 'patcher', archive_reason: 'Replaced' }
	});

	assert.deepEqual(tokens, ['superseded: Replaced']);
});
