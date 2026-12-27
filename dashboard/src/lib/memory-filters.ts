export const LIFECYCLE_STATUS_VALUES = [
	'active',
	'archived',
	'forgotten',
	'superseded',
	'expired'
] as const;

export type LifecycleStatus = (typeof LIFECYCLE_STATUS_VALUES)[number];

export type RecordsLifecycleSelectValue = '' | 'all' | LifecycleStatus;

export const MAX_PROJECT_FILTER_CHARS = 200;

const LIFECYCLE_STATUS_SET: ReadonlySet<string> = new Set(LIFECYCLE_STATUS_VALUES);

export function parseLifecycleStatus(raw: string | null | undefined): LifecycleStatus | null {
	const normalized = (raw ?? '').trim().toLowerCase();
	if (!normalized || !LIFECYCLE_STATUS_SET.has(normalized)) return null;
	return normalized as LifecycleStatus;
}

/**
 * Safely normalizes an optional project filter from URL search params.
 * Returns empty string for blank or overlong (> 200 chars) inputs so page loads
 * never trigger 422 gateway errors.
 */
export function parseProjectFilter(raw: string | null | undefined): string {
	const trimmed = (raw ?? '').trim();
	if (trimmed.length < 1 || trimmed.length > MAX_PROJECT_FILTER_CHARS) return '';
	return trimmed;
}

export function validateRecallProject(raw: unknown):
	| { ok: true; value: string }
	| { ok: false; value: string; message: string } {
	const trimmed = String(raw ?? '').trim();
	if (trimmed.length > MAX_PROJECT_FILTER_CHARS) {
		return {
			ok: false,
			value: trimmed,
			message: `Project filter must be ${MAX_PROJECT_FILTER_CHARS} characters or fewer.`
		};
	}
	return { ok: true, value: trimmed };
}

export function recordsLifecycleSelectValue(
	lifecycleStatus: LifecycleStatus | null,
	includeInactive: boolean
): RecordsLifecycleSelectValue {
	if (lifecycleStatus) return lifecycleStatus;
	return includeInactive ? 'all' : '';
}

export function buildRecordsHref(options: {
	category: string;
	includeInactive: boolean;
	lifecycleStatus: LifecycleStatus | null;
	project: string;
}): string {
	const params = new URLSearchParams();
	params.set('category', options.category);
	if (options.lifecycleStatus) {
		params.set('lifecycle_status', options.lifecycleStatus);
	} else {
		params.set('inactive', String(options.includeInactive));
	}
	const project = parseProjectFilter(options.project);
	if (project) {
		params.set('project', project);
	}
	return `/?${params.toString()}#records`;
}

export function formatRecordsEmptyMessage(options: {
	categoryTitle: string;
	includeInactive: boolean;
	lifecycleStatus: LifecycleStatus | null;
	project: string;
}): string {
	const { categoryTitle, includeInactive, lifecycleStatus, project } = options;
	const projectSuffix = project ? ` for project "${project}"` : '';
	if (lifecycleStatus) {
		return `No ${lifecycleStatus} records in ${categoryTitle}${projectSuffix}.`;
	}
	const inactiveHint = !includeInactive ? ' Try showing inactive memories.' : '';
	return `No records in ${categoryTitle}${projectSuffix}.${inactiveHint}`;
}

export function buildRelatedInactiveHref(
	currentUrl: Pick<URL, 'pathname' | 'searchParams' | 'hash'>,
	includeInactive: boolean
): string {
	const params = new URLSearchParams(currentUrl.searchParams);
	params.delete('related_inactive');
	if (includeInactive) {
		params.set('include_inactive', 'true');
	} else {
		params.delete('include_inactive');
	}
	const query = params.toString();
	return `${currentUrl.pathname}${query ? `?${query}` : ''}${currentUrl.hash ?? ''}`;
}
