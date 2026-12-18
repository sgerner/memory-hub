import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import {
	buildSettingsBrowseHref,
	hasAnyBrowserQueryParam,
	normalizeBrowserPath,
	queryKeyForRoot,
	resolveBrowserPathFromUrl,
	shouldInterceptBrowseClick
} from './settings-browser-navigation.ts';

describe('settings-browser-navigation', () => {
	it('maps browser roots to their query parameter keys', () => {
		assert.equal(queryKeyForRoot('documents'), 'docs_path');
		assert.equal(queryKeyForRoot('obsidian'), 'obsidian_path');
	});

	it('normalizes empty and dot paths to root empty string', () => {
		assert.equal(normalizeBrowserPath(null), '');
		assert.equal(normalizeBrowserPath(undefined), '');
		assert.equal(normalizeBrowserPath(''), '');
		assert.equal(normalizeBrowserPath('.'), '');
		assert.equal(normalizeBrowserPath(' . '), '');
		assert.equal(normalizeBrowserPath('gdrive/reports'), 'gdrive/reports');
	});

	it('synchronizes docs_path while preserving obsidian_path and unrelated query params', () => {
		const url = new URL('http://127.0.0.1:4173/settings?tab=files&obsidian_path=daily&debug=1');
		assert.equal(
			buildSettingsBrowseHref(url, 'documents', 'gdrive/reports'),
			'/settings?tab=files&obsidian_path=daily&debug=1&docs_path=gdrive%2Freports'
		);
	});

	it('synchronizes obsidian_path while preserving docs_path and unrelated query params', () => {
		const url = new URL('http://127.0.0.1:4173/settings?foo=bar&docs_path=gdrive');
		assert.equal(
			buildSettingsBrowseHref(url, 'obsidian', 'projects/active'),
			'/settings?foo=bar&docs_path=gdrive&obsidian_path=projects%2Factive'
		);
	});

	it('removes query param when navigating to root and default path is root', () => {
		const url = new URL('http://127.0.0.1:4173/settings?foo=bar&docs_path=gdrive&obsidian_path=daily');
		assert.equal(
			buildSettingsBrowseHref(url, 'documents', '', ''),
			'/settings?foo=bar&obsidian_path=daily'
		);
	});

	it('sets explicit empty query param when navigating to root with a non-root default path', () => {
		const url = new URL('http://127.0.0.1:4173/settings?foo=bar&docs_path=gdrive%2Freports');
		assert.equal(
			buildSettingsBrowseHref(url, 'documents', '', 'gdrive'),
			'/settings?foo=bar&docs_path='
		);
	});

	it('resolves browser path from URL params and falls back to default path when absent', () => {
		const initialUrl = new URL('http://127.0.0.1:4173/settings?foo=bar');
		assert.equal(resolveBrowserPathFromUrl(initialUrl, 'documents', 'gdrive'), 'gdrive');
		assert.equal(resolveBrowserPathFromUrl(initialUrl, 'obsidian', '.'), '');

		const explicitRootUrl = new URL('http://127.0.0.1:4173/settings?docs_path=');
		assert.equal(resolveBrowserPathFromUrl(explicitRootUrl, 'documents', 'gdrive'), '');

		const deepLinkUrl = new URL('http://127.0.0.1:4173/settings?docs_path=a/b&obsidian_path=vault');
		assert.equal(resolveBrowserPathFromUrl(deepLinkUrl, 'documents', 'gdrive'), 'a/b');
		assert.equal(resolveBrowserPathFromUrl(deepLinkUrl, 'obsidian', ''), 'vault');
	});

	it('detects whether any browser query param is present', () => {
		assert.equal(hasAnyBrowserQueryParam(new URL('http://127.0.0.1:4173/settings?foo=1')), false);
		assert.equal(hasAnyBrowserQueryParam(new URL('http://127.0.0.1:4173/settings?docs_path=')), true);
		assert.equal(hasAnyBrowserQueryParam(new URL('http://127.0.0.1:4173/settings?obsidian_path=daily')), true);
	});

	it('only intercepts unmodified primary mouse clicks', () => {
		const base = {
			metaKey: false,
			ctrlKey: false,
			shiftKey: false,
			altKey: false,
			button: 0,
			defaultPrevented: false
		};
		assert.equal(shouldInterceptBrowseClick(base), true);
		assert.equal(shouldInterceptBrowseClick({ ...base, metaKey: true }), false);
		assert.equal(shouldInterceptBrowseClick({ ...base, ctrlKey: true }), false);
		assert.equal(shouldInterceptBrowseClick({ ...base, shiftKey: true }), false);
		assert.equal(shouldInterceptBrowseClick({ ...base, altKey: true }), false);
		assert.equal(shouldInterceptBrowseClick({ ...base, button: 1 }), false);
		assert.equal(shouldInterceptBrowseClick({ ...base, defaultPrevented: true }), false);
	});
});
