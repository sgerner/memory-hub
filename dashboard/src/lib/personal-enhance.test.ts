import assert from 'node:assert/strict';
import test from 'node:test';
import { createPersonalEnhancer, resolvePersonalUpdateOptions } from './personal-enhance.ts';

function toFormData(entries: Record<string, string>) {
	const fd = new FormData();
	for (const [k, v] of Object.entries(entries)) {
		fd.set(k, v);
	}
	return fd;
}

function makeFakeForm(initialButtons: Array<{ disabled: boolean }>) {
	const attrs = new Map<string, string>();
	return {
		attrs,
		buttons: initialButtons,
		setAttribute(name: string, value: string) {
			attrs.set(name, value);
		},
		removeAttribute(name: string) {
			attrs.delete(name);
		},
		querySelectorAll() {
			return initialButtons;
		}
	} as unknown as HTMLFormElement & {
		attrs: Map<string, string>;
		buttons: Array<{ disabled: boolean }>;
	};
}

test('resolvePersonalUpdateOptions disables invalidation and reset for non-list-mutating actions', () => {
	for (const intent of ['inspect', 'ask', 'rate']) {
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent }), 'success'),
			{ invalidateAll: false, reset: false },
			`intent=${intent} should not invalidateAll or reset`
		);
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent }), 'failure'),
			{ invalidateAll: false, reset: false },
			`intent=${intent} failure should not invalidateAll or reset`
		);
	}

	for (const event of ['helpful', 'irrelevant', 'missed']) {
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent: 'outcomeMark', event }), 'success'),
			{ invalidateAll: false, reset: false },
			`outcomeMark event=${event} should not invalidateAll or reset`
		);
	}
});

test('resolvePersonalUpdateOptions invalidates all for mutating actions and preserves inputs on failure', () => {
	const mutatingIntents = [
		'finish',
		'editWork',
		'createGoal',
		'watch',
		'stop',
		'review',
		'change',
		'outcomePropose',
		'outcomeDecide'
	];

	for (const intent of mutatingIntents) {
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent }), 'success'),
			{ invalidateAll: true, reset: true },
			`intent=${intent} success should invalidateAll and reset`
		);
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent }), 'failure'),
			{ invalidateAll: true, reset: false },
			`intent=${intent} failure should preserve form inputs`
		);
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent }), 'error'),
			{ invalidateAll: true, reset: false },
			`intent=${intent} error should preserve form inputs`
		);
	}

	for (const event of ['done', 'snooze', 'dismiss']) {
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent: 'outcomeMark', event }), 'success'),
			{ invalidateAll: true, reset: true },
			`outcomeMark event=${event} success should invalidateAll`
		);
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent: 'outcomeMark', event }), 'failure'),
			{ invalidateAll: true, reset: false },
			`outcomeMark event=${event} failure should preserve form inputs`
		);
	}
});

test('createPersonalEnhancer sets aria-busy, disables submit buttons, cancels duplicate submits, and passes update options', async () => {
	const submitted: string[] = [];
	const enhanceFn = createPersonalEnhancer({
		onSubmit: ({ intent, event }) => {
			submitted.push(`${intent}:${event}`);
		}
	});
	const formElement = makeFakeForm([{ disabled: false }, { disabled: true }]);

	let cancelled = false;
	const callback = enhanceFn({
		action: new URL('http://localhost/personal'),
		cancel: () => {
			cancelled = true;
		},
		controller: new AbortController(),
		formData: toFormData({ intent: 'inspect', id: 'work-1' }),
		formElement,
		submitter: null
	});

	assert.equal(cancelled, false);
	assert.equal(formElement.attrs.get('aria-busy'), 'true');
	assert.equal(formElement.buttons[0].disabled, true);
	assert.equal(formElement.buttons[1].disabled, true);
	assert.deepEqual(submitted, ['inspect:']);

	// Duplicate submission while in flight must be cancelled
	let duplicateCancelled = false;
	const duplicateCallback = enhanceFn({
		action: new URL('http://localhost/personal'),
		cancel: () => {
			duplicateCancelled = true;
		},
		controller: new AbortController(),
		formData: toFormData({ intent: 'inspect', id: 'work-1' }),
		formElement,
		submitter: null
	});
	assert.equal(duplicateCancelled, true);
	assert.equal(duplicateCallback, undefined);

	// Complete first submission
	let receivedUpdateArgs: unknown = 'not-called';
	assert.equal(typeof callback, 'function');
	await (callback as Function)({
		action: new URL('http://localhost/personal'),
		formData: toFormData({ intent: 'inspect', id: 'work-1' }),
		formElement,
		result: { type: 'success', status: 200, data: {} },
		update: async (opts: unknown) => {
			receivedUpdateArgs = opts;
		}
	});

	assert.deepEqual(receivedUpdateArgs, { invalidateAll: false, reset: false });
	assert.equal(formElement.attrs.has('aria-busy'), false);
	assert.equal(formElement.buttons[0].disabled, false);
	assert.equal(formElement.buttons[1].disabled, true, 'pre-disabled button must remain disabled');
});

test('createPersonalEnhancer delegates redirect results to default update() and clears busy state on error', async () => {
	const enhanceFn = createPersonalEnhancer();
	const formElement = makeFakeForm([{ disabled: false }]);

	const callback = enhanceFn({
		action: new URL('http://localhost/personal'),
		cancel: () => {},
		controller: new AbortController(),
		formData: toFormData({ intent: 'outcomeMark', event: 'opened', id: 'out-1' }),
		formElement,
		submitter: null
	});

	let updateCalls = 0;
	let updateOpts: unknown = 'sentinel';
	await (callback as Function)({
		action: new URL('http://localhost/personal'),
		formData: toFormData({ intent: 'outcomeMark', event: 'opened', id: 'out-1' }),
		formElement,
		result: { type: 'redirect', status: 303, location: '/personal?view=Outcomes&item=out-1' },
		update: async (opts: unknown) => {
			updateCalls += 1;
			updateOpts = opts;
		}
	});

	assert.equal(updateCalls, 1);
	assert.equal(updateOpts, undefined, 'redirect should call update() with default options');
	assert.equal(formElement.attrs.has('aria-busy'), false);
	assert.equal(formElement.buttons[0].disabled, false);

	// Verify busy state is cleared even if update() rejects
	const errorCallback = enhanceFn({
		action: new URL('http://localhost/personal'),
		cancel: () => {},
		controller: new AbortController(),
		formData: toFormData({ intent: 'finish', id: 'work-1' }),
		formElement,
		submitter: null
	});
	assert.equal(formElement.attrs.get('aria-busy'), 'true');
	await assert.rejects(async () => {
		await (errorCallback as Function)({
			action: new URL('http://localhost/personal'),
			formData: toFormData({ intent: 'finish', id: 'work-1' }),
			formElement,
			result: { type: 'success', status: 200, data: {} },
			update: async () => {
				throw new Error('network failed');
			}
		});
	}, /network failed/);
	assert.equal(formElement.attrs.has('aria-busy'), false);
	assert.equal(formElement.buttons[0].disabled, false);
});
