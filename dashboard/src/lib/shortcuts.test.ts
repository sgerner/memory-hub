import assert from 'node:assert/strict';
import test from 'node:test';
import {
	formatFocusShortcut,
	isApplePlatform,
	isEditableTarget,
	isMemoryFocusShortcut,
	type ShortcutEventLike
} from './shortcuts.ts';

function makeEvent(overrides: Partial<ShortcutEventLike> = {}): ShortcutEventLike {
	return {
		key: 'k',
		ctrlKey: false,
		metaKey: false,
		altKey: false,
		shiftKey: false,
		isComposing: false,
		repeat: false,
		target: null,
		...overrides
	};
}

test('triggers on Ctrl+K and Cmd+K regardless of letter case', () => {
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', ctrlKey: true })), true);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'K', ctrlKey: true })), true);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', metaKey: true })), true);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'K', metaKey: true })), true);
});

test('does not trigger on unmodified / or other unmodified keys', () => {
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: '/' })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k' })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: '/', ctrlKey: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: '/', metaKey: true })), false);
});

test('rejects AltGr, Alt, and Shift modifier combinations', () => {
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', altKey: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', ctrlKey: true, altKey: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', metaKey: true, altKey: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', ctrlKey: true, shiftKey: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', metaKey: true, shiftKey: true })), false);
});

test('rejects IME composition and repeated keydown events', () => {
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', ctrlKey: true, isComposing: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', metaKey: true, isComposing: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', ctrlKey: true, repeat: true })), false);
	assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', metaKey: true, repeat: true })), false);
});

test('rejects events originating from editable targets', () => {
	const editableTargets = [
		{ tagName: 'INPUT' },
		{ tagName: 'textarea' },
		{ tagName: 'SELECT' },
		{ tagName: 'DIV', isContentEditable: true },
		{
			tagName: 'SPAN',
			closest: (selector: string) => (selector.includes('[contenteditable]') ? { tagName: 'DIV' } : null)
		}
	];

	for (const target of editableTargets) {
		assert.equal(isEditableTarget(target), true);
		assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', ctrlKey: true, target })), false);
		assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', metaKey: true, target })), false);
	}
});

test('allows non-editable targets', () => {
	const nonEditableTargets = [
		null,
		{ tagName: 'BODY', closest: () => null },
		{ tagName: 'BUTTON', isContentEditable: false, closest: () => null }
	];

	for (const target of nonEditableTargets) {
		assert.equal(isEditableTarget(target), false);
		assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', ctrlKey: true, target })), true);
		assert.equal(isMemoryFocusShortcut(makeEvent({ key: 'k', metaKey: true, target })), true);
	}
});

test('formats shortcut badge label for Apple vs non-Apple platforms', () => {
	assert.equal(isApplePlatform('MacIntel'), true);
	assert.equal(isApplePlatform('macOS'), true);
	assert.equal(isApplePlatform('iPad'), true);
	assert.equal(isApplePlatform('Linux x86_64'), false);
	assert.equal(isApplePlatform('Win32'), false);
	assert.equal(isApplePlatform(undefined), false);

	assert.equal(formatFocusShortcut('MacIntel'), '⌘K');
	assert.equal(formatFocusShortcut('macOS'), '⌘K');
	assert.equal(formatFocusShortcut('Linux x86_64'), 'Ctrl+K');
	assert.equal(formatFocusShortcut('Win32'), 'Ctrl+K');
	assert.equal(formatFocusShortcut(), 'Ctrl+K');
});
