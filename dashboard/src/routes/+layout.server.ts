import { env } from '$env/dynamic/private';

export const load = () => ({
	mailEnabled: Boolean(env.MEMORY_DASHBOARD_PASSWORD && env.MEMORY_MAIL_ADMIN_TOKEN)
});
