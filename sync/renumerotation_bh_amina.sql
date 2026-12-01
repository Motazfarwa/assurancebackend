-- =====================================================================================================================
-- Renumbering of the BH ASSURANCES and AMINA police numbers, as was done for GAT:
--   BRANCHE + ANNEE + NUMERO  ->  ANNEE + BRANCHE + NUMERO      example BH : 7012025000031 -> 2025701000031
--
-- Same rules as renumerotation_polices.sql: a 3-digit branch code of the company (TBranche) + a real year (1990 to next
-- year) + digits; the new number not already used; the old one not used by another company. TPolice, TQuittance and
-- every other table holding the police number are updated together (otherwise the quittances, dépenses, sinistres...
-- lose their police, as happened when only TPolice was changed). Each change is kept in dbo."TPoliceRenumerotation".
--
-- HOW TO RUN (pgAdmin, Query Tool, on the Render database):
--   1. Run part 1 (APERÇU) alone: it changes nothing.
--   2. Select part 2 (from BEGIN to COMMIT) and run it. To test first, replace COMMIT with ROLLBACK.
--   3. Run part 3 (VÉRIFICATION): every count must be 0.
-- If an error says "current transaction is aborted": run  ROLLBACK;  alone, then start again at step 2.
-- =====================================================================================================================

-- ---------------------------------------------------------------------------------------------------------------------
-- 1. APERÇU (read-only): the numbers that will change
-- ---------------------------------------------------------------------------------------------------------------------
SELECT k.nom_compagnie, TRIM(p.num_int) AS ancien,
       SUBSTRING(TRIM(p.num_int) FROM 4 FOR 4) || LEFT(TRIM(p.num_int), 3) || SUBSTRING(TRIM(p.num_int) FROM 8) AS nouveau,
       (SELECT COUNT(*) FROM dbo."TQuittance" q WHERE TRIM(q.num_int) = TRIM(p.num_int)) AS quittances
FROM dbo."TPolice" p
JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
WHERE UPPER(TRIM(k.nom_compagnie)) IN ('BH ASSURANCES', 'AMINA')
  AND TRIM(p.num_int) ~ '^[0-9]{3}(19|20)[0-9]{2}[0-9]+$'
  AND SUBSTRING(TRIM(p.num_int) FROM 4 FOR 4)::int BETWEEN 1990 AND EXTRACT(YEAR FROM now())::int + 1
  AND EXISTS (SELECT 1 FROM dbo."TBranche" b WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = LEFT(TRIM(p.num_int), 3))
ORDER BY 1, 2;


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
SELECT DISTINCT p.code_compagnie, TRIM(p.num_int) AS ancien,
       SUBSTRING(TRIM(p.num_int) FROM 4 FOR 4) || LEFT(TRIM(p.num_int), 3) || SUBSTRING(TRIM(p.num_int) FROM 8) AS nouveau
FROM dbo."TPolice" p
JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
WHERE UPPER(TRIM(k.nom_compagnie)) IN ('BH ASSURANCES', 'AMINA')
  AND TRIM(p.num_int) ~ '^[0-9]{3}(19|20)[0-9]{2}[0-9]+$'
  AND SUBSTRING(TRIM(p.num_int) FROM 4 FOR 4)::int BETWEEN 1990 AND EXTRACT(YEAR FROM now())::int + 1
  AND EXISTS (SELECT 1 FROM dbo."TBranche" b WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = LEFT(TRIM(p.num_int), 3));

-- left alone: the old number also used by another company's police, a number already renumbered once, a new number taken
DELETE FROM renum m
WHERE EXISTS (SELECT 1 FROM dbo."TPolice" o WHERE TRIM(o.num_int) = m.ancien AND o.code_compagnie IS DISTINCT FROM m.code_compagnie)
   OR EXISTS (SELECT 1 FROM dbo."TPoliceRenumerotation" r WHERE r.nouveau = m.ancien)
   OR EXISTS (SELECT 1 FROM dbo."TPolice" o WHERE TRIM(o.num_int) = m.nouveau);

-- the branch the app reads from the number's start: kept on the police before the number changes
UPDATE dbo."TPolice" p SET code_branche = LEFT(m.ancien, 3)
FROM renum m WHERE TRIM(p.num_int) = m.ancien AND COALESCE(TRIM(p.code_branche), '') = '';

-- TPolice, TQuittance and every other table: num_int, num_police, Num_Int1, Num_Int2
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
        EXECUTE format('UPDATE dbo.%I x SET %I = m.nouveau FROM renum m WHERE TRIM(x.%I) = m.ancien',
                       col.table_name, col.column_name, col.column_name);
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

COMMIT;   -- <== ROLLBACK to test without changing anything


-- ---------------------------------------------------------------------------------------------------------------------
-- 3. VÉRIFICATION (read-only): all 0 after the renumbering
-- ---------------------------------------------------------------------------------------------------------------------
SELECT
  (SELECT COUNT(*) FROM dbo."TPolice" p JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
    WHERE UPPER(TRIM(k.nom_compagnie)) IN ('BH ASSURANCES', 'AMINA') AND TRIM(p.num_int) IN (SELECT ancien FROM dbo."TPoliceRenumerotation")) AS polices_ancien_numero,
  (SELECT COUNT(*) FROM dbo."TQuittance" q WHERE TRIM(q.num_int) IN
     (SELECT r.ancien FROM dbo."TPoliceRenumerotation" r JOIN dbo."TCompagnie" k ON k.code_compagnie = r.code_compagnie
      WHERE UPPER(TRIM(k.nom_compagnie)) IN ('BH ASSURANCES', 'AMINA'))) AS quittances_ancien_numero,
  (SELECT COUNT(*) FROM dbo."TQuittance" q WHERE TRIM(q.num_int) <> '' AND NOT EXISTS (SELECT 1 FROM dbo."TPolice" p WHERE TRIM(p.num_int) = TRIM(q.num_int))
     AND TRIM(q.num_int) IN (SELECT nouveau FROM dbo."TPoliceRenumerotation")) AS quittances_sans_police;
