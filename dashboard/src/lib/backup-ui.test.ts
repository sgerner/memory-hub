import assert from 'node:assert/strict';
import test from 'node:test';
import { flattenBackupManifest, getBackupErrorSuggestion } from './backup-ui.ts';

test('flattenBackupManifest includes nested mail_journal metadata', () => {
	const rows = flattenBackupManifest({
		generated_at: '2026-12-13T10:00:00Z',
		mail_journal: {
			file: 'mail-journal/actions.sqlite',
			captured_at: '2026-12-13T09:59:59Z',
			sha256: 'deadbeef'
		}
	});
	assert.deepEqual(rows, [
		{ key: 'generated_at', value: '2026-12-13T10:00:00Z' },
		{ key: 'mail_journal.file', value: 'mail-journal/actions.sqlite' },
		{ key: 'mail_journal.captured_at', value: '2026-12-13T09:59:59Z' },
		{ key: 'mail_journal.sha256', value: 'deadbeef' }
	]);
});

test('getBackupErrorSuggestion returns actionable hints for mail-actions failures', () => {
	const hint = getBackupErrorSuggestion(
		'Failed to snapshot mail journal from mail-actions: curl: (7) Failed to connect; the previous backup was retained'
	);
	assert.match(hint, /mail-actions/);
	assert.match(hint, /MEMORY_MAIL_ADMIN_TOKEN/);
	assert.match(hint, /retained/);

	const publishHint = getBackupErrorSuggestion('Failed to publish mail journal snapshot: permission denied');
	assert.match(publishHint, /mail-actions/);
});
