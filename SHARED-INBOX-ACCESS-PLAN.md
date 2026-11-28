# Shared inbox access: owner + client

## Goal
Two people sign in with their own accounts and work in the same Setter inbox. Both see the same Instagram conversations, settings, follow-up tasks, and history. There is one company workspace and one connected Instagram account.

## Implemented in this checkout
- Supabase Auth email/password sign-in; public signup is not provided.
- Server-side Supabase user verification and refresh, with HTTP-only session cookies.
- An email allowlist (`APP_ALLOWED_EMAILS`) and owner/member roles (`APP_OWNER_EMAIL`, or first allowlisted email by default).
- Authentication gate on the Flask UI and API routes, including dashboard, inbox, tasks, prompts, and Meta OAuth setup.
- Owner-only chat reset, prompt management, and Instagram connection setup.
- Sign-out controls and login redirect on the app pages; removed the shared Unibox bearer-key UI.
- Supabase project URL and publishable key configured in local `.env`; no password or service-role key was added.

## Edge cases handled
- Logged-out and non-allowlisted users are rejected by server middleware, including direct API requests.
- Login errors don't reveal whether an email is registered or allowlisted.
- Session cookies are HTTP-only and SameSite=Lax; Vercel forces Secure cookies. Local HTTP remains usable.
- Refresh tokens are rotated through Supabase Auth when access tokens expire. Sign-out clears cookies and asks Supabase to revoke the session.
- Mutating requests with an Origin header are checked against the current host (and configured public host).
- Prompt editing, reset, and Meta account connection require the owner role.
- No client-side Supabase service key or raw auth token is used.

## Setup still needed before the two people can sign in
1. In Supabase Auth, invite/create your account and your client's account. There is no public signup.
2. In local `.env`, set `APP_ALLOWED_EMAILS=your-email,client-email` and `APP_OWNER_EMAIL=your-email`.
3. Restart the local app once after setting those environment values. For Vercel, set the same values in project environment settings.
4. Link this project folder to a Git repository and Vercel project before deploying. This checkout currently has no Git remote, `.vercel` link, or Vercel CLI, so I cannot publish it from here.

## Release checks
- Confirm each invited account can sign in and sees the same inbox.
- Confirm a non-allowlisted account and a logged-out direct API request are rejected.
- Confirm the member cannot reset chats, edit prompts, or connect/disconnect the Instagram account.
- Confirm the owner can use those controls, and that Instagram webhooks and the existing manual-review setting still work.
- Set the Supabase Auth site URL and allowed redirect URLs to the final HTTPS hostname; update `META_REDIRECT_URI` to the same deployed callback path.

This is a two-person shared workspace, not a customer-facing multi-tenant SaaS. Instagram credentials and conversations intentionally remain shared between these two allowlisted accounts.
