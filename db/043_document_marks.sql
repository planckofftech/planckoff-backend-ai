-- Whether a drawing set's door marks number each door or name a kind of door.
--
--     psql "$SUPABASE_DB_URL" -f db/043_document_marks.sql
--
-- Safe to run before or after the code that goes with it. Until it has run,
-- every set is stored and edited as before, and a set that marks its doors by
-- type is told apart, where it must be, from its own stored boxes.
--
-- ---------------------------------------------------------------------------
-- Why a set needs it
-- ---------------------------------------------------------------------------
-- Most sets give every door its own number. Some give a mark to a kind of
-- door and print it beside every door of that kind: D6 beside seven doors is
-- seven doors, each stored as its own box with tag D6. Every edit that finds
-- "the" box of a door by its number -- removing a page, putting it back,
-- undoing an area read -- has to know which kind of set it is editing, and the
-- plan read that decided it has long finished.
--
-- documents.marks_are
--     'type' where a mark names a kind of door, 'door' where each door has its
--     own number, '' where the set did not show which (read as 'door'). Set by
--     each plan read.
--
-- documents.doors_per_mark
--     The schedule's own count of doors under each mark, {"D6": 7, ...}, where
--     it prints one. Empty otherwise.

alter table documents
    add column if not exists marks_are text not null default '';

alter table documents
    add column if not exists doors_per_mark jsonb not null default '{}'::jsonb;
