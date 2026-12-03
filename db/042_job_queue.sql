-- Reading jobs that outlive the server that took them.
--
--     psql "$SUPABASE_DB_URL" -f db/042_job_queue.sql
--
-- Safe to run before or after the code that goes with it. Until it has run,
-- background jobs run as they always did: in the memory of the server that
-- answered the upload, and lost if it stops.
--
-- ---------------------------------------------------------------------------
-- Why
-- ---------------------------------------------------------------------------
-- A job of twenty-two drawing sets is read one set at a time -- two at once
-- is an out-of-memory kill on the host -- and each set's doors are then
-- located on its plans, also one at a time. The reads and plan passes waiting
-- their turn lived in the memory of the server that took the uploads. A
-- deploy, a crash or a scale-down an hour in lost every one of them: their
-- jobs were reported "interrupted, upload it again" long after, and nothing
-- ever ran them.
--
-- Now a job carries everything needed to run it, and each server takes
-- waiting jobs from this table, oldest first, as it has room. A server that
-- stops hands its jobs back; one that dies stops beating, and its jobs are
-- taken by another, or by itself when it is back.
--
-- reading_jobs.params
--     What the job runs with: for a read, the stored file's key, its name and
--     the reading options; for a plan pass, the doors to look for and the
--     sheets or doors to look at. Null on a job the queue does not run --
--     one from before this, or an area read -- which runs as before.
--
-- reading_jobs.attempts
--     How many times a server has taken the job. A set that takes the server
--     down with it is taken again, once; then it is failed, rather than
--     taking every server down in turn. A server stopping in the ordinary
--     way hands its jobs back without counting it.
--
-- reading_jobs.claimed_by
--     The server running it -- host, process and a random part.
--
-- reading_jobs.heartbeat_at
--     Last time the server running it said it still was. Every 30 seconds;
--     a job silent for ten minutes is taken by another server.
--
-- claim_reading_job(worker, stale_seconds, max_attempts)
--     Takes the oldest job waiting, or the oldest whose server went silent,
--     and marks it reading for `worker`. Two servers asking at once get
--     different jobs (skip locked). Plan reads on one set run in the order
--     asked, as before, and so do box reads of its schedule: one is not taken
--     while an earlier one of its kind on the same set is still waiting or
--     running.

alter table reading_jobs add column if not exists params jsonb;
alter table reading_jobs add column if not exists attempts int not null default 0;
alter table reading_jobs add column if not exists claimed_by text;
alter table reading_jobs add column if not exists heartbeat_at timestamptz;

create index if not exists reading_jobs_waiting
    on reading_jobs (created_at)
    where params is not null and status in ('queued', 'reading');

create or replace function claim_reading_job(p_worker text,
                                             p_stale_seconds int,
                                             p_max_attempts int)
returns setof reading_jobs
language plpgsql
security definer
set search_path = public
as $$
begin
    return query
    update reading_jobs j
       set status = 'reading',
           claimed_by = p_worker,
           heartbeat_at = now(),
           updated_at = now(),
           attempts = j.attempts + 1
     where j.id = (
         select c.id
           from reading_jobs c
          where c.params is not null
            and c.attempts < p_max_attempts
            and (c.status = 'queued'
                 or (c.status = 'reading'
                     and coalesce(c.heartbeat_at, c.updated_at)
                         < now() - make_interval(secs => p_stale_seconds)))
            -- Plan reads on one set replace each other's boxes, and box
            -- reads of its schedule each other's doors: each in order.
            and (c.kind not in ('plan', 'schedule_area') or not exists (
                    select 1
                      from reading_jobs o
                     where o.document_id = c.document_id
                       and o.kind = c.kind
                       and o.id <> c.id
                       and o.created_at < c.created_at
                       and o.status in ('queued', 'reading')
                       -- A queued job counts however long it has waited; one
                       -- the queue does not run, only until it looks stale.
                       and (o.params is not null
                            or o.updated_at > now() - interval '120 minutes')))
          order by c.created_at
          limit 1
          for update skip locked)
    returning j.*;
end
$$;

revoke all on function claim_reading_job(text, int, int) from public;
grant execute on function claim_reading_job(text, int, int) to service_role;

comment on column reading_jobs.params is
    'What a queued job runs with; null on jobs the queue does not run.';
comment on column reading_jobs.attempts is
    'Times a server took the job; failed after the second that never finished.';
comment on column reading_jobs.claimed_by is
    'The server running the job.';
comment on column reading_jobs.heartbeat_at is
    'Last time the server running the job said it still was.';
