export type LifecycleAction = 'archive' | 'forget' | 'restore';

export type DerivedSynthesisRef = {
	category?: string;
	id?: string | number;
};

export type LifecycleResponse = {
	derived_syntheses?: DerivedSynthesisRef[];
	derived_syntheses_truncated?: boolean;
	derived_syntheses_lookup_unavailable?: boolean;
	warning?: string;
};

export function formatForgetMessage(response: LifecycleResponse | null | undefined): string {
	const syntheses = Array.isArray(response?.derived_syntheses)
		? response.derived_syntheses.filter(
				(item): item is DerivedSynthesisRef =>
					Boolean(
						item &&
							typeof item === 'object' &&
							item.id !== undefined &&
							item.id !== null &&
							String(item.id).trim()
					)
			)
		: [];
	const warning = response?.warning?.trim();
	if (warning) {
		return `Memory forgotten. Warning: ${warning}`;
	}
	if (response?.derived_syntheses_lookup_unavailable) {
		return 'Memory forgotten. Warning: Derived synthesis lookup was unavailable; review related syntheses manually.';
	}
	if (syntheses.length === 0) {
		if (response?.derived_syntheses_truncated) {
			return 'Memory forgotten. Warning: Derived synthesis lookup was truncated; additional active derived syntheses may still reference this note.';
		}
		return 'Memory forgotten.';
	}
	const ids = syntheses.map((item) => {
		const synthId = String(item.id).trim();
		const synthCategory =
			typeof item.category === 'string' && item.category.trim() ? item.category.trim() : 'agent';
		return `${synthCategory}/${synthId}`;
	});
	const count = syntheses.length;
	const noun =
		count === 1
			? 'active derived synthesis still references'
			: 'active derived syntheses still reference';
	const suffix = response?.derived_syntheses_truncated ? ' (more may exist)' : '';
	return `Memory forgotten. Warning: ${count} ${noun} this note (${ids.join(', ')})${suffix}. Review or archive them if needed.`;
}

export function formatLifecycleMessage(
	action: LifecycleAction,
	response: LifecycleResponse | null | undefined
): string {
	if (action === 'restore') {
		return 'Memory restored.';
	}
	if (action === 'archive') {
		return 'Memory archived.';
	}
	return formatForgetMessage(response);
}
