declare global {
	namespace App { interface PageState { followUp?: { subject: string; body: string } } }
}

export {};
