export type ManifestEntry = {
	key: string;
	value: string;
};

export function flattenBackupManifest(
	manifest: Record<string, unknown>,
	prefix = ''
): ManifestEntry[] {
	const rows: ManifestEntry[] = [];

	for (const [key, value] of Object.entries(manifest)) {
		const fullKey = prefix ? `${prefix}.${key}` : key;
		if (value === null || value === undefined) {
			rows.push({ key: fullKey, value: '—' });
		} else if (Array.isArray(value)) {
			if (value.length === 0) {
				rows.push({ key: fullKey, value: '[]' });
			} else if (value.every((item) => item === null || typeof item !== 'object')) {
				rows.push({ key: fullKey, value: value.map((item) => (item === null ? 'null' : String(item))).join(', ') });
			} else {
				value.forEach((item, index) => {
					const itemKey = `${fullKey}[${index}]`;
					if (item !== null && typeof item === 'object' && !Array.isArray(item)) {
						rows.push(...flattenBackupManifest(item as Record<string, unknown>, itemKey));
					} else {
						rows.push({ key: itemKey, value: item === null ? '—' : String(item) });
					}
				});
			}
		} else if (typeof value === 'object') {
			const nested = Object.entries(value as Record<string, unknown>);
			if (nested.length === 0) {
				rows.push({ key: fullKey, value: '{}' });
			} else {
				rows.push(...flattenBackupManifest(value as Record<string, unknown>, fullKey));
			}
		} else {
			rows.push({ key: fullKey, value: String(value) });
		}
	}

	return rows;
}

export function getBackupErrorSuggestion(error?: string): string {
	const err = (error ?? '').toLowerCase();
	const rollbackFailed =
		err.includes('rollback failed') ||
		err.includes('partial publish') ||
		err.includes('mismatched');
	const confirmedRetained =
		!rollbackFailed &&
		(err.includes('previous backup was retained') ||
			err.includes('previous snapshot was retained') ||
			err.includes('rollback succeeded'));
	const isMailError =
		err.includes('mail-actions') ||
		err.includes('mail journal') ||
		err.includes('mail_journal') ||
		err.includes('actions.sqlite');

	if (rollbackFailed) {
		if (isMailError) {
			return 'Partial publish detected during mail journal backup: rollback failed and files in backups/ may be mismatched. Inspect backups/ (including any .previous.* copies), mail-actions, and backup-stager logs before restoring.';
		}
		return 'Partial publish detected: rollback failed and files in backups/ may be mismatched. Inspect backups/ (including any .previous.* copies) and backup-stager logs before restoring.';
	}

	if (
		err.includes('did not become ready') ||
		err.includes('timed out') ||
		err.includes('pg_isready') ||
		(err.includes('postgresql') && err.includes('ready'))
	) {
		return 'Verify the PostgreSQL container is running and reachable on the backup network, or increase BACKUP_DB_READY_TIMEOUT_SECONDS.';
	}

	if (err.includes('pg_dump')) {
		return 'Check PostgreSQL credentials, connectivity, and backup-stager logs for pg_dump errors; the previous valid backup was retained.';
	}

	if (err.includes('pg_restore')) {
		return 'The staged dump failed pg_restore verification; inspect backup-stager logs and available disk space. The previous valid backup was retained.';
	}

	if (isMailError) {
		if (confirmedRetained) {
			return 'Verify the mail-actions container is running and MEMORY_MAIL_ADMIN_TOKEN matches across compose.mail.yml, then inspect backup-stager logs; the previous valid snapshot was retained.';
		}
		return 'Verify the mail-actions container is running and MEMORY_MAIL_ADMIN_TOKEN matches across compose.mail.yml, then inspect backups/ and backup-stager logs before restoring to verify snapshot consistency.';
	}

	if (err.includes('archive') || err.includes('tar') || err.includes('settings source')) {
		if (confirmedRetained) {
			return 'Verify the settings directory mount exists and is readable by backup-stager, and check container logs for tar errors; the previous valid backup was retained.';
		}
		return 'Verify the settings directory mount exists and is readable by backup-stager, and check container logs for tar errors.';
	}

	if (confirmedRetained) {
		return 'Ensure the backup destination directory is writable and the filesystem has sufficient space, then inspect backup-stager logs; the previous valid backup was retained.';
	}

	if (err.includes('publish')) {
		return 'Ensure the backup destination directory is writable and the filesystem has sufficient space, then inspect backups/ and backup-stager logs before restoring to verify snapshot consistency.';
	}

	return 'Ensure the backup destination directory is writable and the filesystem has sufficient space, then inspect backup-stager logs.';
}
