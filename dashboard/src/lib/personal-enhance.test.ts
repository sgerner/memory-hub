import assert from 'node:assert/strict';
import test from 'node:test';
import {
	PERSONAL_INVALIDATION_KEY,
	createPersonalEnhancer,
	resolvePersonalUpdateOptions,
	shouldInvalidatePersonal
} from './personal-enhance.ts';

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
		assert.equal(
			shouldInvalidatePersonal(toFormData({ intent: 'outcomeMark', event }), 'success'),
			false,
			`outcomeMark event=${event} should not trigger scoped invalidation`
		);
	}
});

test('resolvePersonalUpdateOptions disables invalidateAll and shouldInvalidatePersonal targets mutating actions', () => {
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
			{ invalidateAll: false, reset: true },
			`intent=${intent} success should use scoped invalidation and reset`
		);
		assert.equal(
			shouldInvalidatePersonal(toFormData({ intent }), 'success'),
			true,
			`intent=${intent} success should trigger scoped invalidation`
		);
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent }), 'failure'),
			{ invalidateAll: false, reset: false },
			`intent=${intent} failure should preserve form inputs`
		);
		assert.equal(
			shouldInvalidatePersonal(toFormData({ intent }), 'failure'),
			false,
			`intent=${intent} failure should not trigger scoped invalidation`
		);
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent }), 'error'),
			{ invalidateAll: false, reset: false },
			`intent=${intent} error should preserve form inputs`
		);
		assert.equal(
			shouldInvalidatePersonal(toFormData({ intent }), 'error'),
			false,
			`intent=${intent} error should not trigger scoped invalidation`
		);
	}

	for (const event of ['done', 'snooze', 'dismiss']) {
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent: 'outcomeMark', event }), 'success'),
			{ invalidateAll: false, reset: true },
			`outcomeMark event=${event} success should use scoped invalidation`
		);
		assert.equal(
			shouldInvalidatePersonal(toFormData({ intent: 'outcomeMark', event }), 'success'),
			true,
			`outcomeMark event=${event} success should trigger scoped invalidation`
		);
		assert.deepEqual(
			resolvePersonalUpdateOptions(toFormData({ intent: 'outcomeMark', event }), 'failure'),
			{ invalidateAll: false, reset: false },
			`outcomeMark event=${event} failure should preserve form inputs`
		);
		assert.equal(
			shouldInvalidatePersonal(toFormData({ intent: 'outcomeMark', event }), 'failure'),
			false,
			`outcomeMark event=${event} failure should not trigger scoped invalidation`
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

test('createPersonalEnhancer triggers scoped app:personal invalidation on mutating success and reports errors to onResult', async () => {
	const invalidated: string[] = [];
	const results: Array<{ intent: string; event: string; resultType: string }> = [];
	const enhanceFn = createPersonalEnhancer({
		invalidate: async (resource) => {
			invalidated.push(resource);
		},
		onResult: ({ intent, event, resultType }) => {
			results.push({ intent, event, resultType });
		}
	});
	const formElement = makeFakeForm([{ disabled: false }]);

	const okCallback = enhanceFn({
		action: new URL('http://localhost/personal'),
		cancel: () => {},
		controller: new AbortController(),
		formData: toFormData({ intent: 'outcomeMark', event: 'done', id: 'out-1' }),
		formElement,
		submitter: null
	});
	let okUpdateArgs: unknown = null;
	await (okCallback as Function)({
		action: new URL('http://localhost/personal'),
		formData: toFormData({ intent: 'outcomeMark', event: 'done', id: 'out-1' }),
		formElement,
		result: { type: 'success', status: 200, data: {} },
		update: async (opts: unknown) => {
			okUpdateArgs = opts;
		}
	});
	assert.deepEqual(okUpdateArgs, { invalidateAll: false, reset: true });
	assert.deepEqual(invalidated, [PERSONAL_INVALIDATION_KEY]);
	assert.deepEqual(results, [{ intent: 'outcomeMark', event: 'done', resultType: 'success' }]);

	const irrelevantCallback = enhanceFn({
		action: new URL('http://localhost/personal'),
		cancel: () => {},
		controller: new AbortController(),
		formData: toFormData({ intent: 'outcomeMark', event: 'irrelevant', id: 'out-irr' }),
		formElement,
		submitter: null
	});
	await (irrelevantCallback as Function)({
		action: new URL('http://localhost/personal'),
		formData: toFormData({ intent: 'outcomeMark', event: 'irrelevant', id: 'out-irr' }),
		formElement,
		result: { type: 'success', status: 200, data: {} },
		update: async () => {}
	});
	assert.deepEqual(invalidated, [PERSONAL_INVALIDATION_KEY], 'irrelevant relies on optimistic hide without refetch');
	assert.deepEqual(results[1], { intent: 'outcomeMark', event: 'irrelevant', resultType: 'success' });

	const failCallback = enhanceFn({
		action: new URL('http://localhost/personal'),
		cancel: () => {},
		controller: new AbortController(),
		formData: toFormData({ intent: 'outcomeMark', event: 'done', id: 'out-2' }),
		formElement,
		submitter: null
	});
	await (failCallback as Function)({
		action: new URL('http://localhost/personal'),
		formData: toFormData({ intent: 'outcomeMark', event: 'done', id: 'out-2' }),
		formElement,
		result: { type: 'failure', status: 409, data: {} },
		update: async () => {}
	});
	assert.deepEqual(invalidated, [PERSONAL_INVALIDATION_KEY], 'failure must not invalidate');
	assert.deepEqual(results[2], { intent: 'outcomeMark', event: 'done', resultType: 'failure' });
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
