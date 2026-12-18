export type BrowserRoot = 'documents' | 'obsidian';

export function queryKeyForRoot(root: BrowserRoot): 'docs_path' | 'obsidian_path' {
	return root === 'documents' ? 'docs_path' : 'obsidian_path';
}

export function normalizeBrowserPath(value: string | null | undefined): string {
	if (!value) {
		return '';
	}
	const trimmed = value.trim();
	return trimmed === '.' ? '' : trimmed;
}

export function buildSettingsBrowseHref(
	currentUrl: URL,
	root: BrowserRoot,
	targetPath: string,
	defaultPath = ''
): string {
	const next = new URLSearchParams(currentUrl.searchParams);
	const key = queryKeyForRoot(root);
	const normalizedTarget = normalizeBrowserPath(targetPath);
	const normalizedDefault = normalizeBrowserPath(defaultPath);

	if (normalizedTarget) {
		next.set(key, normalizedTarget);
	} else if (normalizedDefault) {
		next.set(key, '');
	} else {
		next.delete(key);
	}

	const query = next.toString();
	return `${currentUrl.pathname}${query ? `?${query}` : ''}`;
}

export function resolveBrowserPathFromUrl(
	url: URL,
	root: BrowserRoot,
	defaultPath = ''
): string {
	const key = queryKeyForRoot(root);
	if (url.searchParams.has(key)) {
		return normalizeBrowserPath(url.searchParams.get(key));
	}
	return normalizeBrowserPath(defaultPath);
}

export function hasAnyBrowserQueryParam(url: URL): boolean {
	return url.searchParams.has('docs_path') || url.searchParams.has('obsidian_path');
}

export function shouldInterceptBrowseClick(
	event: Pick<MouseEvent, 'metaKey' | 'ctrlKey' | 'shiftKey' | 'altKey' | 'button' | 'defaultPrevented'>
): boolean {
	return (
		!event.defaultPrevented &&
		!event.metaKey &&
		!event.ctrlKey &&
		!event.shiftKey &&
		!event.altKey &&
		event.button === 0
	);
}
