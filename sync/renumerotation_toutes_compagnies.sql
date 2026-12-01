-- =====================================================================================================================
-- Police numbers of every company: BRANCHE + ANNEE + NUMERO  ->  ANNEE + BRANCHE + NUMERO
--   GAT   (branche 3 chiffres) : 01220261566 -> 20260121566
--   CARTE (branche 2 chiffres) : 2519970897  -> 1997250897
--   BH    (branche 3 chiffres) : 7012025000031 -> 2025701000031
--
-- The length of the branch code is the company's "Nbr_Chiffre_Code" (TCompagnie). A number is renumbered only when:
--   * it starts with a branch code of its company (TBranche), then a year 19xx / 20xx, then at least one digit;
--   * that year is the year of the police (date de création / date d'effet, one year apart at most): numbers such as
--     STAR 521196219 (« 1962 » for a police of 1985) are left alone;
--   * the new number is not already used, the old one is not used by another company, it was not renumbered before.
-- TPolice, TQuittance and every other table holding the police number (num_int, num_police, Num_Int1, Num_Int2) are
-- updated together: a num_police equal to the old num_int follows it, a different num_police (the company's own number,
-- CARTE 25327143) is kept. Each change is kept in dbo."TPoliceRenumerotation" (part 4 undoes it).
--
-- HOW TO RUN (pgAdmin, Query Tool, on the Render database):
--   1. Run part 1 (APERÇU) alone: it changes nothing.
--   2. Select part 2, from BEGIN to COMMIT, and run it (ROLLBACK instead of COMMIT to test).
--   3. Run part 3 (VÉRIFICATION): it must return 0.
-- "current transaction is aborted": run  ROLLBACK;  alone, then part 2 again.
-- =====================================================================================================================

-- ---------------------------------------------------------------------------------------------------------------------
-- 1. APERÇU (read-only)
-- ---------------------------------------------------------------------------------------------------------------------
WITH cible AS (
    SELECT DISTINCT p.code_compagnie, TRIM(k.nom_compagnie) AS compagnie, TRIM(p.num_int) AS ancien,
           SUBSTRING(TRIM(p.num_int) FROM l.n + 1 FOR 4) || LEFT(TRIM(p.num_int), l.n) || SUBSTRING(TRIM(p.num_int) FROM l.n + 5) AS nouveau
    FROM dbo."TPolice" p
    JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
    CROSS JOIN LATERAL (SELECT COALESCE(NULLIF(k."Nbr_Chiffre_Code", 0), 3) AS n) l
    WHERE TRIM(p.num_int) ~ ('^[0-9]{' || l.n || '}(19|20)[0-9]{2}[0-9]+$')
      AND EXISTS (SELECT 1 FROM dbo."TBranche" b WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = LEFT(TRIM(p.num_int), l.n))
      AND SUBSTRING(TRIM(p.num_int) FROM l.n + 1 FOR 4)::int
          BETWEEN EXTRACT(YEAR FROM LEAST(p.date_creation, p.effet))::int - 1 AND EXTRACT(YEAR FROM GREATEST(p.date_creation, p.effet))::int + 1
)
SELECT compagnie, COUNT(*) AS polices, MIN(ancien || ' -> ' || nouveau) AS exemple
FROM cible GROUP BY compagnie ORDER BY polices DESC;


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
SELECT DISTINCT p.code_compagnie, l.n, TRIM(p.num_int) AS ancien,
       SUBSTRING(TRIM(p.num_int) FROM l.n + 1 FOR 4) || LEFT(TRIM(p.num_int), l.n) || SUBSTRING(TRIM(p.num_int) FROM l.n + 5) AS nouveau
FROM dbo."TPolice" p
JOIN dbo."TCompagnie" k ON k.code_compagnie = p.code_compagnie
CROSS JOIN LATERAL (SELECT COALESCE(NULLIF(k."Nbr_Chiffre_Code", 0), 3) AS n) l
WHERE TRIM(p.num_int) ~ ('^[0-9]{' || l.n || '}(19|20)[0-9]{2}[0-9]+$')
  AND EXISTS (SELECT 1 FROM dbo."TBranche" b WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = LEFT(TRIM(p.num_int), l.n))
  AND SUBSTRING(TRIM(p.num_int) FROM l.n + 1 FOR 4)::int
      BETWEEN EXTRACT(YEAR FROM LEAST(p.date_creation, p.effet))::int - 1 AND EXTRACT(YEAR FROM GREATEST(p.date_creation, p.effet))::int + 1;

-- left alone: the old number also used by another company, a number already renumbered once, a new number already taken
DELETE FROM renum m
WHERE EXISTS (SELECT 1 FROM dbo."TPolice" o WHERE TRIM(o.num_int) = m.ancien AND o.code_compagnie IS DISTINCT FROM m.code_compagnie)
   OR EXISTS (SELECT 1 FROM dbo."TPoliceRenumerotation" r WHERE r.nouveau = m.ancien)
   OR EXISTS (SELECT 1 FROM dbo."TPolice" o WHERE TRIM(o.num_int) = m.nouveau);

-- the branch the app reads from the number's start: kept on the police (empty, or not a branch of its company such as
-- CARTE « 252 » for the branch 25)
UPDATE dbo."TPolice" p SET code_branche = LEFT(m.ancien, m.n)
FROM renum m
WHERE TRIM(p.num_int) = m.ancien
  AND NOT EXISTS (SELECT 1 FROM dbo."TBranche" b WHERE b.code_compagnie = p.code_compagnie AND TRIM(b.code_branche) = TRIM(COALESCE(p.code_branche, '')));

-- TPolice, TQuittance and every other table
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
-- 3. VÉRIFICATION (read-only): 0 = no police and no quittance left with an old number
-- ---------------------------------------------------------------------------------------------------------------------
SELECT
  (SELECT COUNT(*) FROM dbo."TPolice" p WHERE TRIM(p.num_int) IN (SELECT ancien FROM dbo."TPoliceRenumerotation")) AS polices_ancien_numero,
  (SELECT COUNT(*) FROM dbo."TQuittance" q WHERE TRIM(q.num_int) IN (SELECT ancien FROM dbo."TPoliceRenumerotation")) AS quittances_ancien_numero;


-- ---------------------------------------------------------------------------------------------------------------------
-- 4. ANNULER (only if needed, run alone): every old number back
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
