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

// Filled by sync workers; hand-written notes don't belong there.
const SYNCED_CATEGORIES = ['emails', 'obsidian', 'documents', 'code'];

export const NO_WRITE_CATEGORY_MESSAGE =
	'No writable memory category is enabled. Enable "agent" or a custom category to save memories.';

/** Where the dashboard writes hand-written memories; undefined when nowhere is suitable. */
export function writeCategory(categories: readonly string[] = MEMORY_CATEGORIES): string | undefined {
	if (categories.includes('agent')) return 'agent';
	return categories.find((name) => !SYNCED_CATEGORIES.includes(name));
}

export function isWritableMemoryCategory(
	category: string,
	categories: readonly string[] = MEMORY_CATEGORIES
): boolean {
	return categories.includes(category) && !SYNCED_CATEGORIES.includes(category);
}

/** Target category for superseding a memory: keep a writable source category, else fall back to writeCategory(). */
export function supersedeTargetCategory(
	previousCategory: string,
	categories: readonly string[] = MEMORY_CATEGORIES
): string | undefined {
	if (isWritableMemoryCategory(previousCategory, categories)) return previousCategory;
	return writeCategory(categories);
}

/** Built-in names from a fixed menu plus any enabled custom categories. */
export function withCustomCategories(builtin: readonly string[]): string[] {
	const custom = MEMORY_CATEGORIES.filter((name) => !DEFAULT_MEMORY_CATEGORIES.includes(name));
	return [...new Set([...builtin, ...custom])];
}
