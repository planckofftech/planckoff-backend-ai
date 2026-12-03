-- A set of drawings whose doors are scheduled in another set.
--
--     psql "$SUPABASE_DB_URL" -f db/041_schedule_link.sql
--
-- Safe to run before or after the code that goes with it. Until it has run, a
-- file with no door schedule is turned away as it always was ("no door
-- schedule found"), and linking one by hand (PATCH /documents/{id}) answers
-- 503.
--
-- ---------------------------------------------------------------------------
-- Why a set may hold no doors of its own
-- ---------------------------------------------------------------------------
-- TRWD's job is two volumes, one per site. Volume I carries RC1's plans and the
-- only door schedule, A-601, listing both sites' doors -- DA-100A.. for RC1
-- and DB-100A.. for CC1. Volume II carries CC1's plans and no schedule at all.
-- Read alone, Volume II was turned away as "no door schedule found", and CC1's
-- doors were never looked for on the only drawings that show them.
--
-- 014 joined a schedule file and its drawings into one document, because
-- they are one takeoff in two envelopes. That still holds for them. This is
-- not that: Volume I has drawings of its own, Volume II is a second set of
-- drawings for some of the same schedule's doors, and a document can show the
-- pages of only one file -- sheets are keyed by document and page number. So
-- Volume II is a document of its own, with its own sheets and boxes, and says
-- which set's schedule its doors are in.
--
-- documents.schedule_document_id
--     The set whose schedule lists this set's doors. Null on an ordinary set,
--     which schedules its own, and on drawings no set's schedule was found to
--     match. Filled when the drawings are read -- the set in the same job
--     whose door numbers they print -- or by a person. Cleared if that set is
--     deleted.
--
-- documents.schedule_link_by_person
--     True once a person has set or cleared the link. From then on reading
--     either set again leaves it alone.

alter table documents
    add column if not exists schedule_document_id uuid
        references documents(id) on delete set null;

alter table documents
    add column if not exists schedule_link_by_person boolean not null default false;

create index if not exists documents_by_schedule_document
    on documents (schedule_document_id) where schedule_document_id is not null;

comment on column documents.schedule_document_id is
    'The set whose door schedule lists this set''s doors, when this set has '
    'none of its own -- TRWD Volume II, whose doors are in Volume I''s A-601.';
comment on column documents.schedule_link_by_person is
    'True once a person set or cleared schedule_document_id; reads leave it be.';
