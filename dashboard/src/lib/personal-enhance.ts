import type { ActionResult, SubmitFunction } from '@sveltejs/kit';

export const PERSONAL_INVALIDATION_KEY = 'app:personal';

export type PersonalUpdateOptions = {
	invalidateAll: boolean;
	reset: boolean;
};

export type PersonalSubmitContext = {
	intent: string;
	event: string;
	formData: FormData;
};

export type PersonalResultContext = {
	intent: string;
	event: string;
	formData: FormData;
	resultType: ActionResult['type'];
};

export type PersonalEnhancerOptions = {
	onSubmit?: (context: PersonalSubmitContext) => void;
	onResult?: (context: PersonalResultContext) => void;
	invalidate?: (resource: string) => Promise<void>;
};

const NO_INVALIDATE_INTENTS = new Set(['inspect', 'ask', 'rate']);
const NO_INVALIDATE_OUTCOME_EVENTS = new Set(['helpful', 'irrelevant', 'missed']);
const SUBMIT_BUTTON_SELECTOR = 'button:not([type="button"]):not([type="reset"]), input[type="submit"]';

export function shouldInvalidatePersonal(
	formData: FormData,
	resultType?: ActionResult['type']
): boolean {
	if (resultType === 'failure' || resultType === 'error' || resultType === 'redirect') {
		return false;
	}
	const intent = String(formData.get('intent') ?? '').trim();
	const event = String(formData.get('event') ?? '').trim();
	return !(
		NO_INVALIDATE_INTENTS.has(intent) ||
		(intent === 'outcomeMark' && NO_INVALIDATE_OUTCOME_EVENTS.has(event))
	);
}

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
		invalidateAll: false,
		reset: !preserveOnFailure
	};
}

// Disabling the submit button and applying the action result both drop focus to <body>.
// Return it to the button, else to the heading of its list item, a neighbouring item or the section.
function focusRestorer(formElement: HTMLFormElement, submitter: HTMLElement | null) {
	const item = formElement.closest?.('article');
	const items = item ? Array.from(item.parentElement!.querySelectorAll(':scope > article')) : [];
	const index = item ? items.indexOf(item) : 0;
	const region = formElement.closest?.('details, section, main');

	return () => {
		if (!submitter || document.activeElement !== document.body) return;
		if (submitter.isConnected) {
			submitter.focus();
			if (document.activeElement === submitter) return;
		}
		// The item itself, then those after it, then those before it.
		const nearby = [...items.slice(index), ...items.slice(0, index).reverse()];
		const survivor = nearby.find((element) => element.isConnected);
		const target =
			submitter.closest('details:not([open])')?.querySelector('summary') ??
			(survivor
				? (survivor.querySelector('h2, h3, h4') ?? survivor)
				: region?.querySelector('h1, h2, summary'));
		if (!(target instanceof HTMLElement)) return;
		if (target.tagName !== 'SUMMARY') target.tabIndex = -1;
		target.focus();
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
		const restoreFocus = focusRestorer(formElement, submitter);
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
			let resultTypeForCallback: ActionResult['type'] = result.type;
			try {
				if (result.type === 'redirect') {
					await update();
				} else {
					const updateOptions = resolvePersonalUpdateOptions(formData, result.type);
					const shouldInvalidate = shouldInvalidatePersonal(formData, result.type);
					await update(updateOptions);
					if (shouldInvalidate && options?.invalidate) {
						await options.invalidate(PERSONAL_INVALIDATION_KEY);
					}
				}
			} catch (err) {
				resultTypeForCallback = 'error';
				throw err;
			} finally {
				inFlight.delete(formElement);
				formElement.removeAttribute?.('aria-busy');
				for (const button of disabledButtons) {
					button.disabled = false;
				}
				if (resultTypeForCallback !== 'redirect') {
					options?.onResult?.({ intent, event, formData, resultType: resultTypeForCallback });
				}
			}

			if (result.type !== 'redirect') {
				// A timeout, not tick(): SvelteKit may move focus to a URL #fragment in its own timeout.
				await new Promise((resolve) => setTimeout(resolve));
				restoreFocus();
			}
		};
	};
}
