// Single source of truth for enabled memory categories, mirroring the agent gateway:
// MEMORY_CATEGORIES, narrowed by MEMORY_GATEWAY_CATEGORIES when that is set.
// The server reads its environment; the browser has none, so the root layout
// passes the server's list to setMemoryCategories before any page renders.
export const DEFAULT_MEMORY_CATEGORIES = ['agent', 'emails', 'obsidian', 'documents', 'code'];

export function enabledCategories(env: Record<string, string | undefined>): string[] {
	const split = (value: string) => value.split(',').map((name) => name.trim());
	const configured = split(env.MEMORY_CATEGORIES ?? DEFAULT_MEMORY_CATEGORIES.join(',')).filter((name) =>
		/^[a-z][a-z0-9_]{0,62}$/.test(name)
	);
	if (env.MEMORY_GATEWAY_CATEGORIES === undefined) return configured;
	const allowed = new Set(split(env.MEMORY_GATEWAY_CATEGORIES));
	return configured.filter((name) => allowed.has(name));
}

export const MEMORY_CATEGORIES: string[] = enabledCategories(globalThis.process?.env ?? {});

/** Updates the list in place so existing imports see it. */
export function setMemoryCategories(categories: readonly string[]): void {
	MEMORY_CATEGORIES.splice(0, MEMORY_CATEGORIES.length, ...categories);
}

export function isValidMemoryCategory(category: string): boolean {
	return MEMORY_CATEGORIES.includes(category);
}
