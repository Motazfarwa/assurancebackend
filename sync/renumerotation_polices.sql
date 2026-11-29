-- =====================================================================================================================
-- Renumbering of the police numbers: BRANCHE + ANNEE + NUMERO  ->  ANNEE + BRANCHE + NUMERO
--   example GAT : 01220261566  -> 20260121566      045201600019 -> 201604500019
--
-- A number is renumbered only when:
--   * its policy belongs to one of the companies listed below (GAT only by default);
--   * it is 3 digits + a year 19xx / 20xx + at least one digit;
--   * its first 3 digits are a branch code of that company (TBranche);
--   * the new number is not already used by another policy, and the old one is not used by another company.
-- Every table holding the police number (num_int, num_police, Num_Int1/2 ...) is updated, the policy's branch code is
-- filled when it was empty (the app reads the branch from it), and each old / new number is kept in
-- dbo."TPoliceRenumerotation" so the change can be undone (see the end of this file).
--
-- HOW TO RUN (psql or pgAdmin, on the database):
--   1. Run part 1 (APERÇU) alone: it changes nothing and lists what would be renumbered.
--   2. Run the whole file: it ends with COMMIT. To test first, replace the last COMMIT with ROLLBACK.
-- =====================================================================================================================

-- ---------------------------------------------------------------------------------------------------------------------
-- 1. APERÇU (read-only)
-- ---------------------------------------------------------------------------------------------------------------------
WITH cible AS (
    SELECT p.code_compagnie, TRIM(p.num_int) AS ancien
    FROM dbo."TPolice" p
    JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
    WHERE UPPER(TRIM(k.nom_compagnie)) IN ('GAT')                       -- <== companies to renumber
      AND TRIM(p.num_int) ~ '^[0-9]{3}(19|20)[0-9]{2}[0-9]+$'
      AND EXISTS (SELECT 1 FROM dbo."TBranche" b WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = LEFT(TRIM(p.num_int), 3))
)
SELECT DISTINCT code_compagnie, ancien,
       SUBSTRING(ancien FROM 4 FOR 4) || LEFT(ancien, 3) || SUBSTRING(ancien FROM 8) AS nouveau
FROM cible ORDER BY ancien LIMIT 200;


-- ---------------------------------------------------------------------------------------------------------------------
-- 2. RENUMÉROTATION
-- ---------------------------------------------------------------------------------------------------------------------
BEGIN;

CREATE TABLE IF NOT EXISTS dbo."TPoliceRenumerotation" (
    ancien varchar(20) PRIMARY KEY,
    nouveau varchar(20) NOT NULL,
    code_compagnie integer,
    date_renumerotation timestamp NOT NULL DEFAULT now()
);

CREATE TEMP TABLE renum ON COMMIT DROP AS
WITH cible AS (
    SELECT DISTINCT p.code_compagnie, TRIM(p.num_int) AS ancien
    FROM dbo."TPolice" p
    JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
    WHERE UPPER(TRIM(k.nom_compagnie)) IN ('GAT')                       -- <== same companies as the aperçu
      AND TRIM(p.num_int) ~ '^[0-9]{3}(19|20)[0-9]{2}[0-9]+$'
      AND EXISTS (SELECT 1 FROM dbo."TBranche" b WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = LEFT(TRIM(p.num_int), 3))
)
SELECT c.code_compagnie, c.ancien, SUBSTRING(c.ancien FROM 4 FOR 4) || LEFT(c.ancien, 3) || SUBSTRING(c.ancien FROM 8) AS nouveau
FROM cible c
-- the old number used by a policy of another company: left alone (the other tables do not say which one it is)
WHERE NOT EXISTS (SELECT 1 FROM dbo."TPolice" o WHERE TRIM(o.num_int) = c.ancien AND o.code_compagnie IS DISTINCT FROM c.code_compagnie)
-- already renumbered once: left alone
  AND NOT EXISTS (SELECT 1 FROM dbo."TPoliceRenumerotation" r WHERE r.nouveau = c.ancien);

-- the new number already taken by another policy: left alone (listed by the NOTICE below)
DELETE FROM renum m WHERE EXISTS (SELECT 1 FROM dbo."TPolice" o WHERE TRIM(o.num_int) = m.nouveau);
CREATE UNIQUE INDEX ON renum (ancien);

-- The branch the app reads from the number's start: kept on the policy before the number changes.
UPDATE dbo."TPolice" p SET code_branche = LEFT(m.ancien, 3)
FROM renum m WHERE TRIM(p.num_int) = m.ancien AND COALESCE(TRIM(p.code_branche), '') = '';

-- Every column holding a police number, in every table of the schema.
DO $$
DECLARE
    col record;
    n bigint;
    total bigint := 0;
BEGIN
    FOR col IN
        SELECT c.table_name, c.column_name
        FROM information_schema.columns c
        JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE'
        WHERE c.table_schema = 'dbo'
          AND LOWER(c.column_name) IN ('num_int', 'num_int1', 'num_int2', 'num_police')
          AND c.data_type IN ('character varying', 'character', 'text')
          AND c.table_name <> 'TPoliceRenumerotation'
    LOOP
        EXECUTE format(
            'UPDATE dbo.%I x SET %I = m.nouveau FROM renum m WHERE TRIM(x.%I) = m.ancien',
            col.table_name, col.column_name, col.column_name
        );
        GET DIAGNOSTICS n = ROW_COUNT;
        IF n > 0 THEN
            RAISE NOTICE '%.% : % ligne(s)', col.table_name, col.column_name, n;
            total := total + n;
        END IF;
    END LOOP;
    RAISE NOTICE 'Polices renumérotées : %, lignes mises à jour : %', (SELECT COUNT(*) FROM renum), total;
END $$;

INSERT INTO dbo."TPoliceRenumerotation" (ancien, nouveau, code_compagnie)
SELECT ancien, nouveau, code_compagnie FROM renum
ON CONFLICT (ancien) DO NOTHING;

COMMIT;   -- <== replace with ROLLBACK to test without changing anything


-- ---------------------------------------------------------------------------------------------------------------------
-- 3. ANNULER (only if needed): puts the old numbers back everywhere. Run it alone.
-- ---------------------------------------------------------------------------------------------------------------------
-- BEGIN;
-- DO $$
-- DECLARE col record;
-- BEGIN
--     FOR col IN
--         SELECT c.table_name, c.column_name FROM information_schema.columns c
--         JOIN information_schema.tables t ON t.table_schema = c.table_schema AND t.table_name = c.table_name AND t.table_type = 'BASE TABLE'
--         WHERE c.table_schema = 'dbo' AND LOWER(c.column_name) IN ('num_int', 'num_int1', 'num_int2', 'num_police')
--           AND c.data_type IN ('character varying', 'character', 'text') AND c.table_name <> 'TPoliceRenumerotation'
--     LOOP
--         EXECUTE format('UPDATE dbo.%I x SET %I = r.ancien FROM dbo."TPoliceRenumerotation" r WHERE TRIM(x.%I) = r.nouveau',
--                        col.table_name, col.column_name, col.column_name);
--     END LOOP;
-- END $$;
-- DELETE FROM dbo."TPoliceRenumerotation";
-- COMMIT;
