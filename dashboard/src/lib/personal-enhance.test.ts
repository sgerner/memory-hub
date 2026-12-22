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

test('createPersonalEnhancer restores focus to a connected submitter when focus dropped to document.body', async () => {
	const prevDocument = globalThis.document;
	const fakeBody = { tagName: 'BODY' };
	let activeElement: unknown = fakeBody;
	let focusCalls = 0;

	const fakeButton = {
		disabled: false,
		isConnected: true,
		focus() {
			assert.equal(this.disabled, false, 'button must be re-enabled before focus() is called');
			focusCalls += 1;
			activeElement = this;
		}
	};

	const formElement = makeFakeForm([fakeButton]);
	(formElement as unknown as { contains: (node: unknown) => boolean }).contains = (node) =>
		node === fakeButton;

	globalThis.document = {
		body: fakeBody,
		get activeElement() {
			return activeElement;
		}
	} as unknown as Document;

	try {
		const enhanceFn = createPersonalEnhancer();
		activeElement = fakeButton;

		// Simulate native browser behavior: disabling the focused button drops activeElement to body.
		const origButtons = formElement.buttons;
		let disabledState = false;
		Object.defineProperty(fakeButton, 'disabled', {
			get() {
				return disabledState;
			},
			set(val: boolean) {
				disabledState = val;
				if (val && activeElement === fakeButton) {
					activeElement = fakeBody;
				}
			}
		});
		assert.equal(origButtons[0], fakeButton);

		// Case 1: explicit submitter
		const callback = enhanceFn({
			action: new URL('http://localhost/personal'),
			cancel: () => {},
			controller: new AbortController(),
			formData: toFormData({ intent: 'inspect', id: 'work-1' }),
			formElement,
			submitter: fakeButton as unknown as HTMLElement
		});
		assert.equal(fakeButton.disabled, true);
		assert.equal(activeElement, fakeBody);

		await (callback as Function)({
			action: new URL('http://localhost/personal'),
			formData: toFormData({ intent: 'inspect', id: 'work-1' }),
			formElement,
			result: { type: 'success', status: 200, data: {} },
			update: async () => {}
		});

		assert.equal(fakeButton.disabled, false);
		assert.equal(focusCalls, 1);
		assert.equal(activeElement, fakeButton);

		// Case 2: submitter is null, falls back to document.activeElement inside formElement
		focusCalls = 0;
		const fallbackCallback = enhanceFn({
			action: new URL('http://localhost/personal'),
			cancel: () => {},
			controller: new AbortController(),
			formData: toFormData({ intent: 'rate', id: 'ans-1' }),
			formElement,
			submitter: null
		});
		assert.equal(activeElement, fakeBody);

		await (fallbackCallback as Function)({
			action: new URL('http://localhost/personal'),
			formData: toFormData({ intent: 'rate', id: 'ans-1' }),
			formElement,
			result: { type: 'success', status: 200, data: {} },
			update: async () => {}
		});

		assert.equal(focusCalls, 1);
		assert.equal(activeElement, fakeButton);

		// Case 3: user moved focus elsewhere while in flight — must not steal focus
		focusCalls = 0;
		const otherControl = { tagName: 'A' };
		const noStealCallback = enhanceFn({
			action: new URL('http://localhost/personal'),
			cancel: () => {},
			controller: new AbortController(),
			formData: toFormData({ intent: 'ask', query: 'roadmap' }),
			formElement,
			submitter: fakeButton as unknown as HTMLElement
		});
		activeElement = otherControl;

		await (noStealCallback as Function)({
			action: new URL('http://localhost/personal'),
			formData: toFormData({ intent: 'ask', query: 'roadmap' }),
			formElement,
			result: { type: 'success', status: 200, data: {} },
			update: async () => {}
		});

		assert.equal(focusCalls, 0);
		assert.equal(activeElement, otherControl);

		// Case 4: submitter disconnected during update — must not call focus()
		focusCalls = 0;
		activeElement = fakeButton;
		const disconnectedCallback = enhanceFn({
			action: new URL('http://localhost/personal'),
			cancel: () => {},
			controller: new AbortController(),
			formData: toFormData({ intent: 'finish', id: 'work-1' }),
			formElement,
			submitter: fakeButton as unknown as HTMLElement
		});
		fakeButton.isConnected = false;

		await (disconnectedCallback as Function)({
			action: new URL('http://localhost/personal'),
			formData: toFormData({ intent: 'finish', id: 'work-1' }),
			formElement,
			result: { type: 'success', status: 200, data: {} },
			update: async () => {}
		});

		assert.equal(focusCalls, 0);
	} finally {
		globalThis.document = prevDocument;
	}
});

test('createPersonalEnhancer invokes onAfterUpdate after re-enabling buttons and skips it on redirect', async () => {
	const prevDocument = globalThis.document;
	const fakeBody = { tagName: 'BODY' };
	let defaultFocusCalls = 0;
	const fakeButton = {
		disabled: false,
		isConnected: true,
		focus() {
			defaultFocusCalls += 1;
		}
	};
	const formElement = makeFakeForm([fakeButton]);

	globalThis.document = {
		body: fakeBody,
		activeElement: fakeBody
	} as unknown as Document;

	const calls: Array<{
		intent: string;
		event: string;
		resultType: string;
		buttonDisabledAtCall: boolean;
		sameSubmitter: boolean;
		sameForm: boolean;
	}> = [];

	try {
		const enhanceFn = createPersonalEnhancer({
			onAfterUpdate: ({ intent, event, result, submitter, formElement: receivedForm }) => {
				calls.push({
					intent,
					event,
					resultType: result.type,
					buttonDisabledAtCall: fakeButton.disabled,
					sameSubmitter: submitter === (fakeButton as unknown as HTMLElement),
					sameForm: receivedForm === formElement
				});
			}
		});

		const callback = enhanceFn({
			action: new URL('http://localhost/personal'),
			cancel: () => {},
			controller: new AbortController(),
			formData: toFormData({ intent: 'outcomeMark', event: 'done', id: 'out-1' }),
			formElement,
			submitter: fakeButton as unknown as HTMLElement
		});
		assert.equal(fakeButton.disabled, true);

		await (callback as Function)({
			action: new URL('http://localhost/personal'),
			formData: toFormData({ intent: 'outcomeMark', event: 'done', id: 'out-1' }),
			formElement,
			result: { type: 'success', status: 200, data: {} },
			update: async () => {}
		});

		assert.equal(calls.length, 1);
		assert.deepEqual(calls[0], {
			intent: 'outcomeMark',
			event: 'done',
			resultType: 'success',
			buttonDisabledAtCall: false,
			sameSubmitter: true,
			sameForm: true
		});
		assert.equal(
			defaultFocusCalls,
			0,
			'default submitter.focus() must not run when onAfterUpdate is provided'
		);

		// Redirect should skip onAfterUpdate
		const redirectCallback = enhanceFn({
			action: new URL('http://localhost/personal'),
			cancel: () => {},
			controller: new AbortController(),
			formData: toFormData({ intent: 'outcomeMark', event: 'opened', id: 'out-1' }),
			formElement,
			submitter: fakeButton as unknown as HTMLElement
		});
		await (redirectCallback as Function)({
			action: new URL('http://localhost/personal'),
			formData: toFormData({ intent: 'outcomeMark', event: 'opened', id: 'out-1' }),
			formElement,
			result: { type: 'redirect', status: 303, location: '/personal?view=Outcomes&item=out-1' },
			update: async () => {}
		});

		assert.equal(calls.length, 1, 'redirect must not invoke onAfterUpdate');
	} finally {
		globalThis.document = prevDocument;
	}
});
