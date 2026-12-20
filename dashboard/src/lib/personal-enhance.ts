import type { ActionResult, SubmitFunction } from '@sveltejs/kit';

export type PersonalUpdateOptions = {
	invalidateAll: boolean;
	reset: boolean;
};

export type PersonalSubmitContext = {
	intent: string;
	event: string;
	formData: FormData;
};

export type PersonalEnhancerOptions = {
	onSubmit?: (context: PersonalSubmitContext) => void;
};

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

	return ({ formElement, formData, cancel }) => {
		if (inFlight.has(formElement)) {
			cancel();
			return;
		}

		const intent = String(formData.get('intent') ?? '').trim();
		const event = String(formData.get('event') ?? '').trim();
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
		};
	};
}
