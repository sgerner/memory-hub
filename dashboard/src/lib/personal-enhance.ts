import type { ActionResult, SubmitFunction } from '@sveltejs/kit';
import { tick } from 'svelte';

export type PersonalUpdateOptions = {
	invalidateAll: boolean;
	reset: boolean;
};

export type PersonalSubmitContext = {
	intent: string;
	event: string;
	formData: FormData;
};

export type PersonalAfterUpdateContext = {
	intent: string;
	event: string;
	formData: FormData;
	result: ActionResult;
	submitter: HTMLElement | null;
	formElement: HTMLFormElement;
};

export type PersonalEnhancerOptions = {
	onSubmit?: (context: PersonalSubmitContext) => void;
	onAfterUpdate?: (context: PersonalAfterUpdateContext) => void | Promise<void>;
};

export function restoreSubmitterFocus(submitter: HTMLElement | null): boolean {
	if (
		submitter?.isConnected &&
		typeof document !== 'undefined' &&
		document.activeElement === document.body
	) {
		submitter.focus();
		return true;
	}
	return false;
}

const NO_INVALIDATE_INTENTS = new Set(['inspect', 'ask', 'rate']);
const NO_INVALIDATE_OUTCOME_EVENTS = new Set(['helpful', 'irrelevant', 'missed']);
const SUBMIT_BUTTON_SELECTOR = 'button:not([type="button"]):not([type="reset"]), input[type="submit"]';

export function resolvePersonalUpdateOptions(
	formData: FormData,
	resultType?: ActionResult['type']
): PersonalUpdateOptions {
	const intent = String(formData.get('intent') ?? '').trim();
	const event = String(formData.get('event') ?? '').trim();

	const noInvalidate =
		NO_INVALIDATE_INTENTS.has(intent) ||
		(intent === 'outcomeMark' && NO_INVALIDATE_OUTCOME_EVENTS.has(event));

	if (noInvalidate) {
		return { invalidateAll: false, reset: false };
	}

	const preserveOnFailure = resultType === 'failure' || resultType === 'error';
	return {
		invalidateAll: true,
		reset: !preserveOnFailure
	};
}

export function createPersonalEnhancer(options?: PersonalEnhancerOptions): SubmitFunction {
	const inFlight = new WeakSet<HTMLFormElement>();

	return ({ formElement, formData, cancel, submitter }) => {
		if (inFlight.has(formElement)) {
			cancel();
			return;
		}

		const intent = String(formData.get('intent') ?? '').trim();
		const event = String(formData.get('event') ?? '').trim();
		const capturedSubmitter: HTMLElement | null =
			submitter ??
			(typeof document !== 'undefined' &&
			document.activeElement &&
			formElement.contains?.(document.activeElement)
				? (document.activeElement as HTMLElement)
				: null);

		inFlight.add(formElement);
		formElement.setAttribute?.('aria-busy', 'true');

		const disabledButtons: Array<HTMLButtonElement | HTMLInputElement> = [];
		const buttons = formElement.querySelectorAll?.<HTMLButtonElement | HTMLInputElement>(
			SUBMIT_BUTTON_SELECTOR
		);
		if (buttons) {
			for (const button of buttons) {
				if (!button.disabled) {
					button.disabled = true;
					disabledButtons.push(button);
				}
			}
		}

		options?.onSubmit?.({ intent, event, formData });

		return async ({ result, update }) => {
			try {
				if (result.type === 'redirect') {
					await update();
				} else {
					await update(resolvePersonalUpdateOptions(formData, result.type));
				}
			} finally {
				inFlight.delete(formElement);
				formElement.removeAttribute?.('aria-busy');
				for (const button of disabledButtons) {
					button.disabled = false;
				}
			}

			if (result.type === 'redirect') {
				return;
			}

			await tick();

			if (options?.onAfterUpdate) {
				await options.onAfterUpdate({
					intent,
					event,
					formData,
					result,
					submitter: capturedSubmitter,
					formElement
				});
			} else {
				restoreSubmitterFocus(capturedSubmitter);
			}
		};
	};
}
