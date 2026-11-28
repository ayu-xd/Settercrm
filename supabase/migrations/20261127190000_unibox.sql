-- Durable Instagram Unibox storage. Tables live outside Supabase's exposed
-- schemas and are accessed only by the app's private PostgreSQL connection.
create schema if not exists setter_private;
revoke all on schema setter_private from public, anon, authenticated;
grant usage, create on schema setter_private to postgres;

create table if not exists setter_private.conversations (
  id text primary key,
  platform text not null default 'instagram',
  account_id text,
  sender_id text,
  display_name text not null default 'Instagram user',
  stage text not null default 'A',
  booking_status text not null default 'unknown',
  unread boolean not null default false,
  last_inbound_at timestamptz,
  last_message_at timestamptz,
  updated_at timestamptz not null default now(),
  payload jsonb not null
);
create unique index if not exists setter_private_conversations_identity_idx
  on setter_private.conversations (account_id, sender_id)
  where account_id is not null and sender_id is not null;
create index if not exists setter_private_conversations_inbox_idx
  on setter_private.conversations (unread desc, last_message_at desc);

create table if not exists setter_private.messages (
  id text primary key,
  conversation_id text not null references setter_private.conversations(id) on delete cascade,
  provider_message_id text,
  direction text not null check (direction in ('in', 'out', 'system')),
  content text not null default '',
  sent_at timestamptz not null,
  attachments jsonb not null default '[]'::jsonb,
  media jsonb,
  delivery_status text,
  payload jsonb not null default '{}'::jsonb
);
create unique index if not exists setter_private_messages_provider_id_idx
  on setter_private.messages (provider_message_id)
  where provider_message_id is not null;
create index if not exists setter_private_messages_thread_idx
  on setter_private.messages (conversation_id, sent_at asc);

alter table setter_private.conversations enable row level security;
alter table setter_private.messages enable row level security;
revoke all on all tables in schema setter_private from public, anon, authenticated;
grant select, insert, update, delete on all tables in schema setter_private to postgres;

