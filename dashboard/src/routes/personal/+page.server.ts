import { env } from '$env/dynamic/private';
import { fail } from '@sveltejs/kit';
import type { ChronicleState, ChronicleVersion, TimelineFilters } from '$lib/chronicle-lineage';
import type { HitExplanation, RecallExplanation } from '$lib/recall-explain';
import { parseEvidencePointers, summarizeTrackedWork, type EvidenceLink } from '$lib/radar-work';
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
	next_step?: string; due_date?: string; owner?: string; version?: number;
	expired?: boolean; expires_at?: string; duplicate_ids?: string[];
	results?: {category:string; id:string; excerpt:string; title:string}[]; evidence?: {category:string; id:string; excerpt:string}[] | {signals:string[]; plan_age_days?:number};
	body?: {name:string; root:string; operation:string; content:string; expectedSha256?:string};
};
type ReviewResult = {item?: Row; accept_result?: unknown};
type Result = {outcomes?: Record<string,number>; subscriptions?: Row[]; items?: Row[]; results?: Row[]; id?: string; partial?: boolean; status?: string; unresolved?: number; as_of_utc?: string; total?: number; expired?: number;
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
	Today:['work','brief'], Inbox:['radar','inbox'], Ask:[], People:['atlas','people'],
	Projects:['atlas','projects'], Library:['atlas','sources'], Timeline:['atlas','timeline'],
	Opportunities:['atlas','opportunities'], Research:['radar','subscriptions'],
	Agents:['operations','summary'], Approvals:['changes','pending'], History:['changes','history']
};

export const load:PageServerLoad = async ({url})=>{
	const requested = url.searchParams.get('view') || 'Today';
	const view = Object.hasOwn(views,requested) ? requested : 'Today';
	const [tool,action] = views[view];
	const base = {view,views:Object.keys(views)};
	if (view === 'Timeline') {
		const filters:Record<string,string> = {};
		for (const key of ['person','project','query','category']) {
			const value = url.searchParams.get(key)?.trim();
			if (value) filters[key] = value.slice(0,256);
		}
		const asOf = url.searchParams.get('as_of')?.trim().slice(0,64) || '';
		const timelineFilters: TimelineFilters = {
			person: filters.person || '',
			project: filters.project || '',
			query: filters.query || '',
			category: filters.category || '',
			as_of: asOf
		};
		const chronicleArgs: Record<string,string|number> = {};
		if (filters.person) chronicleArgs.person = filters.person;
		if (filters.project) chronicleArgs.project = filters.project;
		if (asOf) {
			chronicleArgs.at = asOf;
		} else {
			chronicleArgs.limit = 50;
		}
		const chronicleMode: ChronicleState['mode'] = asOf ? 'asof' : 'history';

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
						error: false
					}
				: {
						items: [],
						mode: chronicleMode,
						asOf: asOf || null,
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
		const filters:Record<string,string | boolean>={};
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
					const result = await call<ReviewResult>('radar','review',{id,decision});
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
		} catch {
			return fail(502,{message:'Could not confirm the result. Check the latest state before retrying.'});
		}
	}
};
