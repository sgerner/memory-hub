/**
 * Convert a free-text label or identifier into a valid, lowercase ASCII HTML ID slug
 * matching `[a-z0-9-]+`. When `index` is provided, it is appended so rows with
 * colliding slugs (e.g. "Work Mailbox" and "Work-Mailbox") or empty/non-ASCII names
 * always receive unique, deterministic IDs.
 */
export function toDomIdSlug(value: string | number | null | undefined, index?: number): string {
	const raw =
		value == null
			? ''
			: typeof value === 'number'
				? Number.isFinite(value)
					? String(value)
					: ''
				: String(value);
	const normalized = raw
		.normalize('NFKD')
		.replace(/[\u0300-\u036f]/g, '')
		.toLowerCase()
		.replace(/[^a-z0-9]+/g, '-')
		.replace(/^-+|-+$/g, '');
	const base = normalized || 'item';
	if (typeof index === 'number' && Number.isFinite(index)) {
		return `${base}-${Math.max(0, Math.trunc(index))}`;
	}
	return base;
}
