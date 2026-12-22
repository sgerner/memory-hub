import { randomUUID } from 'node:crypto';
import { findingUrl, scopes, type OutcomePage, type Finding, type Summary, type Signal, type Watch } from './outcomes';
import { env } from '$env/dynamic/private';
import { fail, isRedirect, redirect, type ActionFailure } from '@sveltejs/kit';
import {
	normalizeKnownAtCutoff,
	type ChronicleState,
	type ChronicleVersion,
	type TimelineFilters
} from '$lib/chronicle-lineage';
import type { HitExplanation, RecallExplanation } from '$lib/recall-explain';
import { isWorkEditable, type WorkDraft, parseEvidencePointers, summarizeTrackedWork, type EvidenceLink } from '$lib/radar-work';
import type { Actions, PageServerLoad } from './$types';

type WorkItemDetail = {
	id?: string;
	description?: unknown;
	evidence_pointers?: unknown;
};

export type InspectedWorkEvidence = {
	id: string;
	evidencePointers: EvidenceLink[];
	description: string | null;
	error: string | null;
};

class BridgeError extends Error {
	status?: number;
	constructor(message: string, status?: number) {
		super(message);
		this.status = status;
	}
}

type Row = {
    calls?:number; p95_ms?:number; errors?:number; bytes?:number; helpful?:number;
    context_calls?:number; abstained?:number; source_count?:number;
    actions?: {tool:string;action:string;calls:number;errors:number}[];
    people?:string[]; projects?:string[];
	id: string; title?: string; name?: string; text?: string; summary?: string; category?: string;
	provenance?: string; recorded_at?: string; explanation?: HitExplanation | null;
	kind?: string; occurred_at?: string; status?: string; actor?: string; query?: string;
	direction?: string; revision?: string; next_step?: string; due_date?: string; owner?: string; version?: number;
	expired?: boolean; expires_at?: string; duplicate_ids?: string[];
	results?: {category:string; id:string; excerpt:string; title:string}[]; evidence?: {category:string; id:string; excerpt:string}[] | {signals:string[]; plan_age_days?:number};
	body?: {name:string; root:string; operation:string; content:string; expectedSha256?:string};
};
type ReviewResult = {item?: Row; accept_result?: unknown};
type Result = {outcomes?: Record<string,number>; subscriptions?: Row[]; items?: Row[]; results?: Row[]; id?: string; partial?: boolean; degraded?: boolean; embedding_fallback?: boolean; failed_categories?: string[]; timed_out_categories?: string[]; status?: string; unresolved?: number; as_of_utc?: string; total?: number; expired?: number;
	explanation?: RecallExplanation | null;
	calls?: number; abstained?: number; p95_ms?: number; bytes?: number; ratings?: Record<string,number>};
type ChronicleResult = { items?: ChronicleVersion[] };

async function call<T = Result>(tool:string, action:string, args:Record<string,unknown>={}):Promise<T> {
	if (!env.HUB_DASHBOARD_TOKEN) throw new Error('Unavailable');
	const response = await fetch('http://personal-hub:3122/tools/'+tool,{
		method:'POST', redirect:'error', signal:AbortSignal.timeout(25000),
		headers:{Authorization:'Bearer '+env.HUB_DASHBOARD_TOKEN,'Content-Type':'application/json'},
		body: JSON.stringify({action,args})
	});
	if (!response.ok) throw new BridgeError('Unavailable', response.status);
	return response.json();
}

const views: Record<string,string[]> = {
	Today:['work','brief'], Inbox:['radar','inbox'], Ask:[], Outcomes:[], People:['atlas','people'],
	Projects:['atlas','projects'], Library:['atlas','sources'], Timeline:['atlas','timeline'],
	Opportunities:['atlas','opportunities'], Research:['radar','subscriptions'],
	Agents:['operations','summary'], Approvals:['changes','pending'], History:['changes','history']
};

const validId = (id:string) => /^[a-zA-Z0-9_.-]{1,128}$/.test(id);
const validDate = (value:string) => !value.startsWith('0000-') && /^\d{4}-\d{2}-\d{2}$/.test(value) &&
	Number.isFinite(Date.parse(value)) && new Date(value).toISOString().startsWith(value);

const workIdPattern = /^[a-zA-Z0-9_-]{1,128}$/;
const isLine = (text:string, max:number) => text.length <= max && !/[\x00-\x1f\x7f]/.test(text);

type WorkResult = {message:string; savedWorkId?:string; workDraft?:WorkDraft; editWorkId?:string};

async function saveWork(form:FormData, get:(field:string) => string):Promise<WorkResult | ActionFailure<WorkResult>> {
	const edit = get('intent') === 'editWork';
	const id = edit ? get('id') : '', version = edit ? Number(get('version')) : 0;
	const request_id = edit ? '' : get('request_id');
	if (edit ? !workIdPattern.test(id) || !Number.isSafeInteger(version) || version < 1 || version > 1_000_000_000
		: !validId(request_id)) {
		return fail(400,{message:'Refresh Today to get the latest form.'});
	}

	const owner = get('owner'), next_step = get('next_step'), due_date = get('due_date');
	const title = edit ? '' : get('title'), project = edit ? '' : get('project');
	const status = edit ? get('status') : '';
	const draft = {id,version,request_id,owner,next_step,due_date,title,project,status};
	const invalid = (message:string) => fail(400,{message,workDraft:draft});
	if (!owner || !isLine(owner,120)) return invalid('Enter an owner of up to 120 characters.');
	if (!isLine(next_step,1000) || (!edit && !next_step)) return invalid('Enter a next step of up to 1,000 characters.');
	if (due_date && !validDate(due_date)) return invalid('Choose a valid due date.');
	if (!edit && (!title || !isLine(title,500) || !isLine(project,150)))
		return invalid('Enter a goal title of up to 500 characters and a project of up to 150.');
	if (edit && (!form.has('next_step') || !form.has('due_date') || !['','blocked','open'].includes(status)))
		return invalid('Check the next step, date and status before saving.');

	try {
		if (!edit) {
			const created = await call<Row>('work','create',{
				kind:'objective',title,owner,next_step,...(due_date ? {due_date} : {}),
				...(project ? {metadata:{project}} : {}),idempotency_key:'goal-' + request_id
			});
			if (!created?.id || !workIdPattern.test(created.id)) throw new Error('Unconfirmed creation');
			return {message:'Goal created.',savedWorkId:created.id};
		}

		// Use the trusted version for time precision and status. Never echo metadata into a write.
		const current = await call<Row>('work','get',{id});
		if (current.id !== id || current.version !== version || !isWorkEditable(current.status))
			return fail(409,{message:'This item changed. Review the latest tracked work before editing again.',editWorkId:id});
		if (status && status !== (current.status === 'blocked' ? 'open' : 'blocked'))
			return invalid('Choose whether to keep the current status or change the blocker.');
		const changes:Record<string,string | null> = {};
		if (owner !== current.owner) changes.owner = owner;
		if (next_step !== (current.next_step ?? '')) changes.next_step = next_step || null;
		if (due_date !== (current.due_date?.slice(0,10) ?? ''))
			changes.due_date = due_date ? due_date + (current.due_date?.slice(10) ?? '') : null;
		if (status) changes.status = status;
		if (!Object.keys(changes).length) return {message:'No changes to save.',savedWorkId:id};
		await call('work','update',{id,expected_version:version,idempotency_key:`edit-${id}-${version}`,...changes});
		return {message:'Tracked work updated.',savedWorkId:id};
	} catch (error) {
		if (error instanceof BridgeError && error.status === 403)
			return fail(403,{message:'The dashboard does not have permission to save this work.',workDraft:draft});
		if (edit && error instanceof BridgeError && [400,409,422].includes(error.status ?? 0))
			return fail(409,{message:'Review the latest tracked work before trying again.',editWorkId:id});
		return fail(502,{message:'Could not confirm the save. Check tracked work before retrying.',workDraft:draft});
	}
}

function sanitizeWatches(watches: {items:Watch[]} | null): Watch[] | null {
	if (!Array.isArray(watches?.items)) return null;
	// A discovered routine's query is an opaque routing key.
	return watches.items.map(w => w.kind === 'routine' ? {...w,query:undefined} : w);
}

async function loadOutcomes(params:URLSearchParams, today:boolean, workId:string):Promise<OutcomePage> {
	const id = params.get('item') || '';
	const requested = params.get('section') || '';
	const section = today ? 'today' : id ? 'detail'
		: ['all','watches','coverage'].includes(requested) ? requested : 'open';
	const feed = ['open','all'].includes(section) ? params.get('feed') || '' : '';
	const result:OutcomePage = {
		section, feed, page:null, watches:null, history:null, summary:null,
		now:Math.floor(Date.now()/1000), requestId:randomUUID()
	};
	if (section === 'watches') {
		result.watches = sanitizeWatches(await call<{items:Watch[]}>('outcomes','watches').catch(() => null));
		return result;
	}

	// Missing coverage, watches, or history must not make work or individual updates unavailable.
	const watchesRequest = section !== 'coverage' ? call<{items:Watch[]}>('outcomes','watches').catch(() => null) : null;
	const summary = section === 'detail' ? null : call<Summary>('outcomes','summary').catch(() => null);
	if (section === 'detail' && validId(id)) {
		const [item, history] = await Promise.all([
			call<Finding>('outcomes','get',{id}).catch(() => null),
			call<{items:Signal[]}>('outcomes','history',{id}).catch(() => null)
		]);
		if (item?.id === id) result.page = {items:[item],total:1};
		if (Array.isArray(history?.items)) result.history = history.items;
	} else if (section !== 'detail' && section !== 'coverage') {
		const limit = today ? 3 : 100;
		const page = await call<{items:Finding[];total:number}>('outcomes','list',{
			limit, ...(workId ? {work_id:workId} : {}), ...(section === 'all' ? {all:true} : {}), ...(feed ? {feed} : {})
		}).catch(() => null);
		if (Array.isArray(page?.items)) result.page = {items:page.items.slice(0,limit),total:page.total};
	}
	const [overview, watches] = await Promise.all([summary,watchesRequest]);
	const sanitizedWatches = sanitizeWatches(watches);
	if (sanitizedWatches) {
		result.watches = sanitizedWatches;
		if (today) result.proposedCount = sanitizedWatches.filter(w => w.state === 'proposed').length;
	}
	if (Array.isArray(overview?.coverage)) result.summary = overview;
	return result;
}

export const load:PageServerLoad = async ({url})=>{
	const requested = url.searchParams.get('view') || 'Today';
	const view = Object.hasOwn(views,requested) ? requested : 'Today';
	const [tool,action] = views[view];
	const selectedRadar = url.searchParams.get('radar') || '';
	const radarId = view === 'Inbox' && validId(selectedRadar) ? selectedRadar : '';
	const base = {view,radarId,views:Object.keys(views),outcomes:null as OutcomePage | null,workId:''};
	if (view === 'Today' || view === 'Outcomes') {
		const selected = url.searchParams.get('work') || '';
		const workId = view === 'Today' && validId(selected) ? selected : '';
		const workRequest: Promise<Result> = workId
			? call<Row>('work','get',{id:workId}).then(({id,version,title,owner,status,kind,due_date,next_step}) =>
				({items:[{id,version,title,owner,status,kind,due_date,next_step}]}))
			: view === 'Today' ? call(tool,action) : Promise.resolve({});
		const [outcomes, work] = await Promise.all([
			loadOutcomes(url.searchParams,view === 'Today',workId), workRequest.catch(() => null)
		]);
		return {...base,outcomes,workId,result:work ?? {} as Result,includeExpired:false,
			chronicle:null,timelineFilters:null,error:work === null};
	}
	if (view === 'Timeline') {
		const filters:Record<string,string> = {};
		for (const key of ['person','project','query','category']) {
			const value = url.searchParams.get(key)?.trim();
			if (value) filters[key] = value.slice(0,256);
		}
		const asOf = url.searchParams.get('as_of')?.trim().slice(0,64) || '';
		const knownAt = url.searchParams.get('known_at')?.trim().slice(0,64) || '';
		const knownAtCutoff = normalizeKnownAtCutoff(knownAt);
		const timelineFilters: TimelineFilters = {
			person: filters.person || '',
			project: filters.project || '',
			query: filters.query || '',
			category: filters.category || '',
			as_of: asOf,
			known_at: knownAt
		};
		const chronicleArgs: Record<string,string|number> = {};
		if (filters.person) chronicleArgs.person = filters.person;
		if (filters.project) chronicleArgs.project = filters.project;
		if (asOf) chronicleArgs.at = asOf;
		if (knownAtCutoff) chronicleArgs.known_at = knownAtCutoff;
		const chronicleMode: ChronicleState['mode'] = asOf || knownAtCutoff ? 'asof' : 'history';
		if (chronicleMode === 'history') {
			chronicleArgs.limit = 50;
		}

		const [atlasOutcome, chronicleOutcome] = await Promise.allSettled([
			call<Result>(tool, action, filters),
			call<ChronicleResult>('chronicle', chronicleMode, chronicleArgs)
		]);

		const chronicle: ChronicleState =
			chronicleOutcome.status === 'fulfilled'
				? {
						items: Array.isArray(chronicleOutcome.value.items) ? chronicleOutcome.value.items : [],
						mode: chronicleMode,
						asOf: asOf || null,
						knownAt: knownAt || null,
						error: false
					}
				: {
						items: [],
						mode: chronicleMode,
						asOf: asOf || null,
						knownAt: knownAt || null,
						error: true
					};

		if (atlasOutcome.status === 'rejected') {
			return {...base,result:{} as Result,includeExpired:false,chronicle,timelineFilters,error:true};
		}
		const result = atlasOutcome.value;
		return {
			...base,
			result:{...result,items:result.items ?? result.subscriptions},
			includeExpired:false,
			chronicle,
			timelineFilters,
			error:false
		};
	}
	const includeExpired = view === 'Inbox' && url.searchParams.get('include_expired') === 'true';
	try {
		const filters:Record<string,string | boolean | number>={};
		if (radarId) filters.limit = 100;
        if (view==='Library') {
            for(const key of ['person','project','query','category']) {
                const value=url.searchParams.get(key);
                if(value) filters[key]=value.slice(0,256);
            }
        }
        if (includeExpired) {
            filters.include_expired = true;
        }
        const result = tool ? await call(tool,action,filters) : {};
		return {...base,result:{...result,items:result.items ?? result.subscriptions},includeExpired,chronicle:null as ChronicleState | null,timelineFilters:null as TimelineFilters | null,error:false};
	} catch {
		return {...base,result:{} as Result,includeExpired,chronicle:null as ChronicleState | null,timelineFilters:null as TimelineFilters | null,error:true};
	}
};

export const actions:Actions = {
	default:async ({request})=>{
		const form = await request.formData();
		const get = (name:string)=>String(form.get(name) || '').trim();
		const id = get('id'), query = get('query'), decision=get('decision');
		try {
			switch(get('intent')){
				case 'outcomeMark': {
					const revision = get('revision'), event = get('event');
					const hours = Number(get('hours') || 24);
					if (!validId(id) || !validId(revision) ||
						!['done','snooze','dismiss','helpful','irrelevant','opened','missed','reopen'].includes(event) ||
						(event === 'snooze' && ![1,24,168].includes(hours))) {
						return fail(400,{message:'Choose an update and a valid action.'});
					}
					const response = await call<{recorded:boolean}>('outcomes','mark',{
						id,revision,event,...(event === 'snooze' ? {hours} : {})
					});
					if (!response.recorded) return fail(409,{message:'Refresh the update before trying again.'});
					if (event === 'opened') redirect(303, findingUrl(id));
					if (event === 'missed') return {message:'Reported as missed. The update stays in its current state.'};
					return {message:event === 'done' ? 'Update marked done. Tracked work is unchanged.'
						: event === 'snooze' ? 'Update snoozed.'
						: event === 'dismiss' ? 'Update dismissed.'
						: event === 'irrelevant' ? 'Marked irrelevant and hidden. You can reopen it from All updates.'
						: event === 'reopen' ? 'Update reopened. It is back in Open updates.'
						: 'Feedback recorded.'};
				}
				case 'outcomePropose': {
					const kind = get('kind'), title = get('title'), next_step = get('next_step');
					const project = get('project'), request_id = get('request_id');
					const scope = get('scope') || 'all', due_date = get('due_date');
					const dated = ['renewal','deadline'].includes(kind);
					if (!validId(request_id) || !title || title.length > 180 || next_step.length > 500 ||
						(dated ? !validDate(due_date) : !['change','opportunity','decision'].includes(kind) ||
						!query || query.length > 240 || !scopes.includes(scope) || project.length > 150)) {
						return fail(400,{message:'Check the watch title, date or phrase, and source.'});
					}
					await call('outcomes','propose',{kind,title,next_step,request_id,
						...(dated ? {due_date} : {query,scope,...(project ? {project} : {})})});
					return {message:'Watch proposed for owner review.'};
				}
				case 'outcomeDecide': {
					const version = Number(get('version')), state = get('state');
					if (!validId(id) || !Number.isSafeInteger(version) || version < 1 ||
						!['active','paused','dismissed'].includes(state)) {
						return fail(400,{message:'Refresh the watch and choose a valid action.'});
					}
					try {
						await call('outcomes','decide',{id,version,state});
						return {message:'Watch ' + (state === 'active' ? 'activated' : state) + '.'};
					} catch (error) {
						if (error instanceof BridgeError && error.status === 403)
							return fail(403,{message:'Only the owner can change a watch.'});
						throw error;
					}
				}
				case 'ask': {
					const explain = form.get('explain') === 'true' || form.get('explain') === 'on';
					if(!query || query.length>500) return fail(400,{message:'Enter a shorter search.', query, explain});
					return {
						answer:await call('focus','context',{query,semantic:true,...(explain ? {explain:true} : {})}),
						query,
						explain
					};
				}
				case 'rate':
					await call('focus','rate',{id,rating:get('rating')});
					return {message:'Feedback recorded.'};
				case 'watch':
					await call('radar','subscribe',{query,interval_days:Number(get('days'))});
					return {message:'Saved research monitor.'};
				case 'stop':
					await call('radar','unsubscribe',{id});
					return {message:'Monitor stopped.'};
				case 'createGoal':
				case 'editWork':
					return saveWork(form,get);
				case 'finish': {
					const version = Number(get('version'));
					if (!id || !Number.isSafeInteger(version) || version < 1) return fail(400,{message:'Refresh Today and try again.'});
					await call('work','update',{id,expected_version:version,status:'done',idempotency_key:`finish-${id}-${version}`});
					return {message:'Work completed.'};
				}
				case 'inspect': {
					if (!id || id.length > 200) return fail(400, { message: 'Select a work item to inspect.' });
					try {
						const detail = await call<WorkItemDetail>('work', 'get', { id });
						const evidencePointers = parseEvidencePointers(detail.evidence_pointers);
						const description =
							typeof detail.description === 'string' && detail.description.trim()
								? detail.description.trim()
								: null;
						const inspectedWork: InspectedWorkEvidence = {
							id,
							evidencePointers,
							description,
							error: null
						};
						return { inspectedWork };
					} catch (err) {
						const status = err instanceof BridgeError ? err.status : undefined;
						const message =
							status === 403
								? 'Supporting evidence is unavailable because this dashboard token does not have work.get permission.'
								: 'Could not load supporting evidence right now. Check the personal bridge and try again.';
						const inspectedWork: InspectedWorkEvidence = {
							id,
							evidencePointers: [],
							description: null,
							error: message
						};
						return fail(status === 403 ? 403 : 502, { message, inspectedWork });
					}
				}
				case 'review': {
					const edits:Record<string,string | null> = {};
					if (get('revision')) edits.revision = get('revision');
					if (decision === 'accept') {
						for (const field of ['owner','next_step','direction']) {
							if (get(field)) edits[field] = get(field);
						}
						if (form.has('due_date')) edits.due_date = get('due_date') || null;
						if ((edits.direction && !['mine','waiting'].includes(edits.direction)) ||
							(edits.owner?.length ?? 0) > 120 || (edits.next_step?.length ?? 0) > 1000 ||
							(edits.due_date && !validDate(edits.due_date)))
							return fail(400,{message:'Check the owner, next step and due date.'});
					}
					const result = await call<ReviewResult>('radar','review',{id,decision,...edits});
					if (decision !== 'accept') return {message:'Dismissed. No tracked work was created.'};
					const trackedWork = summarizeTrackedWork(result.accept_result);
					return {
						message: trackedWork
							? 'Accepted as tracked work.'
							: 'Accepted. Could not confirm the tracked work details — check Today before retrying.',
						trackedWork
					};
				}
				case 'change': {
					const result=await call('changes','review',{id,decision});
					return {message:'Change status — '+result.status};
				}
			}
			return fail(400,{message:'Unknown request.'});
		} catch (error) {
			if (isRedirect(error)) throw error;
			if (error instanceof BridgeError && [400,409,422].includes(error.status ?? 0) &&
				['outcomeDecide','outcomeMark','review'].includes(get('intent'))) {
				return fail(409,{message:'The item may have changed. Review its latest details before trying again.'});
			}
			return fail(502,{message:'Could not confirm the result. Check the latest state before retrying.'});
		}
	}
};
