export const DEFAULT_POLL_INTERVAL_MS = 1500;

export type TimerHandle = ReturnType<typeof setTimeout>;

export type EnrichmentPollerOptions<T> = {
	fetchStatus: (signal: AbortSignal) => Promise<T>;
	onStatus: (status: T) => void;
	onSettled?: () => void;
	shouldContinue: () => boolean;
	intervalMs?: number;
	setTimer?: (fn: () => void, ms: number) => TimerHandle;
	clearTimer?: (timer: TimerHandle | undefined) => void;
};

export type EnrichmentPoller = {
	trigger: () => Promise<void>;
	stop: () => void;
	isStopped: () => boolean;
};

export function createEnrichmentPoller<T>(options: EnrichmentPollerOptions<T>): EnrichmentPoller {
	const {
		fetchStatus,
		onStatus,
		onSettled,
		shouldContinue,
		intervalMs = DEFAULT_POLL_INTERVAL_MS,
		setTimer = (fn, ms) => globalThis.setTimeout(fn, ms),
		clearTimer = (id) => globalThis.clearTimeout(id)
	} = options;

	let timer: TimerHandle | undefined;
	let stopped = false;
	let generation = 0;
	let controller: AbortController | null = null;

	function clearPendingTimer() {
		if (timer !== undefined) {
			clearTimer(timer);
			timer = undefined;
		}
	}

	function abortActiveRequest() {
		if (controller) {
			const active = controller;
			controller = null;
			active.abort();
		}
	}

	async function trigger(): Promise<void> {
		if (stopped) return;

		clearPendingTimer();
		generation += 1;
		const token = generation;
		abortActiveRequest();

		const nextController = new AbortController();
		controller = nextController;

		try {
			const nextStatus = await fetchStatus(nextController.signal);
			if (stopped || token !== generation) return;
			onStatus(nextStatus);
		} catch {
			if (stopped || token !== generation) return;
			// A missed poll is fine. The next one catches up.
		} finally {
			if (controller === nextController) {
				controller = null;
			}
		}

		if (stopped || token !== generation) return;
		onSettled?.();

		if (!stopped && token === generation && shouldContinue()) {
			timer = setTimer(() => {
				timer = undefined;
				void trigger();
			}, intervalMs);
		}
	}

	function stop(): void {
		stopped = true;
		generation += 1;
		clearPendingTimer();
		abortActiveRequest();
	}

	return {
		trigger,
		stop,
		isStopped: () => stopped
	};
}
