import assert from 'node:assert/strict';
import test from 'node:test';
import { toDomIdSlug } from './dom-id.ts';

const VALID_DOM_ID_SLUG = /^[a-z0-9-]+$/;

test('toDomIdSlug converts spaces, casing, and punctuation into lowercase ASCII slugs', () => {
	assert.equal(toDomIdSlug('Work Mailbox'), 'work-mailbox');
	assert.equal(toDomIdSlug('Work Mailbox', 0), 'work-mailbox-0');
	assert.equal(toDomIdSlug("  Bob's Mail! (Work/Home)  ", 2), 'bob-s-mail-work-home-2');
	assert.equal(toDomIdSlug('---already---dashed---', 1), 'already-dashed-1');
});

test('toDomIdSlug handles accented and purely non-ASCII inputs safely', () => {
	assert.equal(toDomIdSlug('Café Résumé', 0), 'cafe-resume-0');
	assert.equal(toDomIdSlug('日本語メール', 3), 'item-3');
	assert.equal(toDomIdSlug('🚀✨', 4), 'item-4');
	assert.equal(toDomIdSlug('   '), 'item');
	assert.equal(toDomIdSlug('', 0), 'item-0');
	assert.equal(toDomIdSlug(null, 1), 'item-1');
	assert.equal(toDomIdSlug(undefined, 2), 'item-2');
});

test('toDomIdSlug prevents collisions when distinct names normalize to the same slug', () => {
	const inputs = ['Work Mailbox', 'Work-Mailbox', 'work   mailbox', 'Work!Mailbox'];
	const ids = inputs.map((name, index) => toDomIdSlug(name, index));

	assert.equal(new Set(ids).size, inputs.length, 'Every row must produce a unique ID');
	for (const id of ids) {
		assert.match(id, VALID_DOM_ID_SLUG, `ID "${id}" must match ${VALID_DOM_ID_SLUG}`);
		assert.ok(!/\s/.test(id), `ID "${id}" must not contain whitespace`);
	}
});
