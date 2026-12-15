const EDITABLE_SELECTOR = 'textarea, input, select, [contenteditable]:not([contenteditable="false"])';
const EDITABLE_TAGS = new Set(['TEXTAREA', 'INPUT', 'SELECT']);

export interface EditableTargetLike {
	tagName?: string;
	isContentEditable?: boolean;
	closest?: (selector: string) => unknown;
}

export interface ShortcutEventLike {
	key: string;
	ctrlKey: boolean;
	metaKey: boolean;
	altKey: boolean;
	shiftKey: boolean;
	isComposing?: boolean;
	repeat?: boolean;
	target: EventTarget | EditableTargetLike | null;
}

export function isEditableTarget(target: EventTarget | EditableTargetLike | null): boolean {
	if (!target || typeof target !== 'object') return false;

	if (typeof HTMLElement !== 'undefined' && target instanceof HTMLElement && target.isContentEditable) {
		return true;
	}

	if (typeof Element !== 'undefined' && target instanceof Element) {
		return Boolean(target.closest(EDITABLE_SELECTOR));
	}

	const candidate = target as EditableTargetLike;
	if (candidate.isContentEditable === true) return true;
	if (typeof candidate.closest === 'function' && candidate.closest(EDITABLE_SELECTOR)) return true;
	if (typeof candidate.tagName === 'string' && EDITABLE_TAGS.has(candidate.tagName.toUpperCase())) return true;
	return false;
}

export function isMemoryFocusShortcut(event: ShortcutEventLike): boolean {
	if (event.isComposing || event.repeat) return false;
	if (event.altKey || event.shiftKey) return false;
	if (!event.ctrlKey && !event.metaKey) return false;
	if (typeof event.key !== 'string' || event.key.toLowerCase() !== 'k') return false;
	if (isEditableTarget(event.target)) return false;
	return true;
}

export function isApplePlatform(platform: string | undefined): boolean {
	return typeof platform === 'string' && /mac|iphone|ipad|ipod/i.test(platform);
}

export function formatFocusShortcut(platform?: string): '⌘K' | 'Ctrl+K' {
	return isApplePlatform(platform) ? '⌘K' : 'Ctrl+K';
}
