import assert from 'node:assert/strict';
import { describe, it } from 'node:test';

import {
	DEFAULT_POLL_INTERVAL_MS,
	createEnrichmentPoller,
	type TimerHandle
} from './enrichment-poller.ts';

type ScheduledTask = {
	id: number;
	runAt: number;
	fn: () => void;
};

function createFakeClock() {
	let now = 0;
	let nextId = 1;
	const tasks = new Map<number, ScheduledTask>();

	const setTimer = (fn: () => void, ms: number): TimerHandle => {
		const id = nextId++;
		tasks.set(id, { id, runAt: now + ms, fn });
		return id as unknown as TimerHandle;
	};

	const clearTimer = (handle: TimerHandle | undefined) => {
		if (handle !== undefined) {
			tasks.delete(handle as unknown as number);
		}
	};

	async function flushMicrotasks(turns = 6) {
		for (let i = 0; i < turns; i += 1) {
			await Promise.resolve();
		}
	}

	async function advanceBy(ms: number) {
		const target = now + ms;
		while (true) {
			let earliest: ScheduledTask | null = null;
			for (const task of tasks.values()) {
				if (task.runAt <= target && (!earliest || task.runAt < earliest.runAt || (task.runAt === earliest.runAt && task.id < earliest.id))) {
					earliest = task;
				}
			}
			if (!earliest) break;
			tasks.delete(earliest.id);
			now = earliest.runAt;
			earliest.fn();
			await flushMicrotasks();
		}
		now = target;
		await flushMicrotasks();
	}

	return {
		setTimer,
		clearTimer,
		advanceBy,
		flushMicrotasks,
		activeTimerCount: () => tasks.size,
		now: () => now
	};
}

type Deferred<T> = {
	promise: Promise<T>;
	resolve: (value: T) => void;
	reject: (reason?: unknown) => void;
	signal: AbortSignal;
};

function createDeferredFetch<T>(options: { rejectOnAbort?: boolean } = {}) {
	const { rejectOnAbort = true } = options;
	const requests: Deferred<T>[] = [];

	const fetchStatus = (signal: AbortSignal): Promise<T> => {
		let resolve!: (value: T) => void;
		let reject!: (reason?: unknown) => void;
		const promise = new Promise<T>((res, rej) => {
			resolve = res;
			reject = rej;
		});
		if (rejectOnAbort) {
			signal.addEventListener(
				'abort',
				() => {
					const err = new Error('The operation was aborted.');
					err.name = 'AbortError';
					reject(err);
				},
				{ once: true }
			);
		}
		requests.push({ promise, resolve, reject, signal });
		return promise;
	};

	return { fetchStatus, requests };
}

describe('createEnrichmentPoller', () => {
	it('aborts in-flight fetch on stop(), skips stale updates, and schedules 0 future timers across 1, 2, 3, and 5 mount cycles', async () => {
		for (const cycles of [1, 2, 3, 5]) {
			const clock = createFakeClock();
			let postUnmountRequests = 0;
			let staleUpdates = 0;

			for (let cycle = 0; cycle < cycles; cycle += 1) {
				let unmounted = false;
				let inFlightCount = 0;
				const activeSignals: AbortSignal[] = [];

				const poller = createEnrichmentPoller<{ state: string }>({
					fetchStatus: (signal) => {
						activeSignals.push(signal);
						inFlightCount += 1;
						if (unmounted) postUnmountRequests += 1;
						return new Promise((resolve, reject) => {
							const rttTimer = clock.setTimer(() => {
								resolve({ state: 'pending' });
							}, 50);
							signal.addEventListener(
								'abort',
								() => {
									clock.clearTimer(rttTimer);
									const err = new Error('Aborted');
									err.name = 'AbortError';
									reject(err);
								},
								{ once: true }
							);
						});
					},
					onStatus: () => {
						if (unmounted) staleUpdates += 1;
					},
					onSettled: () => {
						if (unmounted) staleUpdates += 1;
					},
					shouldContinue: () => true,
					setTimer: clock.setTimer,
					clearTimer: clock.clearTimer
				});

				// Mount triggers initial poll; unmount happens 10ms later while fetch (50ms RTT) is in flight.
				void poller.trigger();
				assert.equal(inFlightCount, 1);
				await clock.advanceBy(10);
				unmounted = true;
				poller.stop();

				assert.equal(poller.isStopped(), true);
				assert.equal(activeSignals[0].aborted, true, `cycle ${cycle + 1} should abort in-flight request`);
				assert.equal(clock.activeTimerCount(), 0, `cycle ${cycle + 1} should leave 0 active timers immediately after stop()`);
			}

			// Advance virtual clock 15.5 seconds after unmounts to confirm 0 leaked requests and 0 disk reads.
			await clock.advanceBy(15_500);
			assert.equal(postUnmountRequests, 0, `expected 0 post-unmount requests for ${cycles} mount cycles`);
			assert.equal(staleUpdates, 0, `expected 0 stale updates for ${cycles} mount cycles`);
			assert.equal(clock.activeTimerCount(), 0, `expected 0 active timers after 15.5s for ${cycles} mount cycles`);
		}
	});

	it('skips stale state updates and timer scheduling even when an in-flight fetch resolves after stop()', async () => {
		const clock = createFakeClock();
		const { fetchStatus, requests } = createDeferredFetch<{ state: string }>({ rejectOnAbort: false });
		let statusUpdates = 0;
		let settledCalls = 0;

		const poller = createEnrichmentPoller<{ state: string }>({
			fetchStatus,
			onStatus: () => {
				statusUpdates += 1;
			},
			onSettled: () => {
				settledCalls += 1;
			},
			shouldContinue: () => true,
			setTimer: clock.setTimer,
			clearTimer: clock.clearTimer
		});

		const pending = poller.trigger();
		assert.equal(requests.length, 1);

		poller.stop();
		assert.equal(requests[0].signal.aborted, true);

		// Simulate a race where the response still resolves after stop()
		requests[0].resolve({ state: 'pending' });
		await pending;

		assert.equal(statusUpdates, 0);
		assert.equal(settledCalls, 0);
		assert.equal(clock.activeTimerCount(), 0);
	});

	it('deduplicates 2, 3, and 5 overlapping trigger() calls, leaving at most 1 active timer and 0 after stop()', async () => {
		for (const overlapCount of [2, 3, 5]) {
			const clock = createFakeClock();
			const { fetchStatus, requests } = createDeferredFetch<{ seq: number }>();
			const applied: number[] = [];

			const poller = createEnrichmentPoller<{ seq: number }>({
				fetchStatus,
				onStatus: (status) => {
					applied.push(status.seq);
				},
				shouldContinue: () => true,
				setTimer: clock.setTimer,
				clearTimer: clock.clearTimer
			});

			const promises: Promise<void>[] = [];
			for (let i = 0; i < overlapCount; i += 1) {
				promises.push(poller.trigger());
			}

			assert.equal(requests.length, overlapCount);
			for (let i = 0; i < overlapCount - 1; i += 1) {
				assert.equal(requests[i].signal.aborted, true, `superseded request ${i} should be aborted`);
			}
			assert.equal(requests[overlapCount - 1].signal.aborted, false, 'latest request should remain active');

			// Resolve the latest request; earlier ones were aborted
			requests[overlapCount - 1].resolve({ seq: overlapCount });
			await Promise.all(promises);

			assert.deepEqual(applied, [overlapCount], `only the latest response should apply for ${overlapCount} overlapping triggers`);
			assert.equal(clock.activeTimerCount(), 1, `at most 1 timer should be active after ${overlapCount} overlapping triggers`);

			// Advancing by one interval should trigger exactly 1 more request
			await clock.advanceBy(DEFAULT_POLL_INTERVAL_MS);
			assert.equal(requests.length, overlapCount + 1);
			assert.equal(clock.activeTimerCount(), 0);

			// Stopping leaves 0 active/orphaned timers
			poller.stop();
			assert.equal(requests[overlapCount].signal.aborted, true);
			assert.equal(clock.activeTimerCount(), 0, `0 orphaned timers should remain after stop() for ${overlapCount} overlapping triggers`);

			await clock.advanceBy(15_500);
			assert.equal(requests.length, overlapCount + 1);
			assert.equal(clock.activeTimerCount(), 0);
		}
	});

	it('treats trigger() after stop() as a no-op (e.g. submit() completing after unmount)', async () => {
		const clock = createFakeClock();
		const { fetchStatus, requests } = createDeferredFetch<{ state: string }>();
		let statusUpdates = 0;

		const poller = createEnrichmentPoller<{ state: string }>({
			fetchStatus,
			onStatus: () => {
				statusUpdates += 1;
			},
			shouldContinue: () => true,
			setTimer: clock.setTimer,
			clearTimer: clock.clearTimer
		});

		poller.stop();
		await poller.trigger();
		await poller.trigger();

		assert.equal(requests.length, 0);
		assert.equal(statusUpdates, 0);
		assert.equal(clock.activeTimerCount(), 0);
	});

	it('retries transient fetch errors after 1500ms while active and still runs onSettled', async () => {
		const clock = createFakeClock();
		const { fetchStatus, requests } = createDeferredFetch<{ state: string }>();
		const applied: string[] = [];
		let settledCount = 0;

		const poller = createEnrichmentPoller<{ state: string }>({
			fetchStatus,
			onStatus: (status) => {
				applied.push(status.state);
			},
			onSettled: () => {
				settledCount += 1;
			},
			shouldContinue: () => applied.at(-1) !== 'signed_in',
			setTimer: clock.setTimer,
			clearTimer: clock.clearTimer
		});

		const first = poller.trigger();
		requests[0].reject(new Error('network blip'));
		await first;

		assert.deepEqual(applied, []);
		assert.equal(settledCount, 1);
		assert.equal(clock.activeTimerCount(), 1);

		// Before 1500ms, no retry has fired yet
		await clock.advanceBy(DEFAULT_POLL_INTERVAL_MS - 1);
		assert.equal(requests.length, 1);

		// At 1500ms, retry fires
		await clock.advanceBy(1);
		assert.equal(requests.length, 2);

		requests[1].resolve({ state: 'signed_in' });
		await clock.flushMicrotasks();

		assert.deepEqual(applied, ['signed_in']);
		assert.equal(settledCount, 2);
		assert.equal(clock.activeTimerCount(), 0);
	});

	it('halts polling when continuation predicates return false', async () => {
		const clock = createFakeClock();
		const { fetchStatus, requests } = createDeferredFetch<{ pending: boolean }>();
		let keepPolling = true;
		let updates = 0;

		const poller = createEnrichmentPoller<{ pending: boolean }>({
			fetchStatus,
			onStatus: (status) => {
				updates += 1;
				keepPolling = status.pending;
			},
			shouldContinue: () => keepPolling,
			setTimer: clock.setTimer,
			clearTimer: clock.clearTimer
		});

		const first = poller.trigger();
		requests[0].resolve({ pending: true });
		await first;
		assert.equal(updates, 1);
		assert.equal(clock.activeTimerCount(), 1);

		await clock.advanceBy(DEFAULT_POLL_INTERVAL_MS);
		assert.equal(requests.length, 2);
		requests[1].resolve({ pending: false });
		await clock.flushMicrotasks();

		assert.equal(updates, 2);
		assert.equal(clock.activeTimerCount(), 0);

		await clock.advanceBy(15_500);
		assert.equal(requests.length, 2);
		assert.equal(clock.activeTimerCount(), 0);
	});
});
