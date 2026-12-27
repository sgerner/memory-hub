import { withCustomCategories } from '../../lib/categories.ts';

export type Finding = {
	id: string;
	revision: string;
	feed: string;
	state: string;
	priority: number;
	coverage?: string;
	title: string;
	reason: string;
	evidence: string[];
	next_step?: string;
	due_date?: string;
	prepared?: string;
	project?: string;
	work_id?: string;
	watch_id?: string | null;
	watch_title?: string | null;
	changed: number;
	quiet_until: number;
	disposition?: string;
};

export type Watch = {
	id: string;
	version: number;
	kind: string;
	state: string;
	actor?: string;
	title: string;
	query?: string;
	scope?: string;
	project?: string;
	next_step?: string;
	due_date?: string;
	evidence: string[];
};

export type CoverageStatus = {
	feed: string;
	state: string;
	checked: number;
};

export type Coverage = CoverageStatus & {
	verified?: number;
	reason: string;
	metrics: Record<string, number>;
};

export type Summary = {
	coverage: Coverage[];
	events: Record<string, number>;
	days: number;
	counts: Record<string, number>;
};

export type Signal = { event: string; actor: string; at: number };
export type OutcomePage = {
	section: string;
	page: { items: Finding[]; total: number } | null;
	feed: string;
	coverage?: CoverageStatus[] | null;
	summary: Summary | null;
	watches: Watch[] | null;
	history: Signal[] | null;
	now: number;
	requestId: string;
	proposedCount?: number;
};

export const watchScopes = () =>
	withCustomCategories(['all', 'emails', 'documents', 'code', 'obsidian', 'agent', 'calendar', 'contacts']);
export const outcomeUrl = '/personal?view=Outcomes';
export const findingUrl = (id: string) => outcomeUrl + '&item=' + encodeURIComponent(id);
export const watchUrl = (id: string) => outcomeUrl + '&section=watches#watch-' + encodeURIComponent(id);

export function timestamp(seconds?: number) {
	if (!seconds) return 'Never';
	const date = new Date(seconds * 1000);
	return Number.isNaN(date.getTime()) ? 'Unknown' : date.toISOString().slice(0, 16).replace('T', ' ') + ' UTC';
}
