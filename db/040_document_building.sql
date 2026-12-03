-- Which building a drawing set is for.
--
--     psql "$SUPABASE_DB_URL" -f db/040_document_building.sql
--
-- Safe to run before or after the code that goes with it. Until it has run,
-- sets are read and stored as before with no building, and naming one by hand
-- (PATCH /documents/{id}) answers 503.
--
-- ---------------------------------------------------------------------------
-- Why a set needs one
-- ---------------------------------------------------------------------------
-- A job of several buildings arrives as one file per building, and each file
-- numbers its doors the way the others do. Spears Crossing's three sets all
-- start at E01; Hardin-Wilmeth's two both run 01 to 20. Nothing clashes in the
-- database -- doors belong to their document -- but a list of the whole job
-- shows door 01 twice with nothing to say which building each is in.
--
-- documents.building
--     'Building 1', 'Building A', or '' for a set that names no building --
--     which is most jobs, and is not a failure. Read off the set's own title
--     blocks when it is read, or its file name when they carry no text.
--
-- documents.building_by_person
--     True once a person has named it (PATCH /documents/{id}). From then on a
--     re-read leaves it alone, '' included: a person who cleared a wrong label
--     does not want it back after the next read.

alter table documents
    add column if not exists building text not null default '';

alter table documents
    add column if not exists building_by_person boolean not null default false;
