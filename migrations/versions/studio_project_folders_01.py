"""Give Studio project folders stable identities and track visible membership."""

import sqlalchemy as sa
from alembic import op

revision = "studio_project_folders_01"
down_revision = "studio_project_markers_01"
branch_labels = None
depends_on = None


def upgrade():
    # Membership cannot change between the backfill snapshot and trigger installation.
    op.execute("LOCK TABLE studio_projects IN SHARE ROW EXCLUSIVE MODE")
    op.create_table(
        "studio_project_folders",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("tenant_id", sa.Uuid(), sa.ForeignKey("tenants.id", ondelete="CASCADE"), nullable=False),
        sa.Column("path", sa.String(200), nullable=False),
        sa.Column("parent_path", sa.String(200), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("direct_project_count", sa.BigInteger(), nullable=False),
        sa.Column("subtree_project_count", sa.BigInteger(), nullable=False),
        sa.UniqueConstraint("tenant_id", "path", name="uq_studio_project_folders_tenant_path"),
        sa.CheckConstraint(
            "direct_project_count >= 0 AND subtree_project_count >= direct_project_count", name="valid_project_counts"
        ),
    )
    op.execute("""
        CREATE FUNCTION studio_project_folder_chain(leaf text)
        RETURNS TABLE(path text, parent_path text) LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE AS $$
            SELECT '/' || array_to_string(parts[1:n], '/'), '/' || array_to_string(parts[1:n-1], '/')
            FROM (SELECT string_to_array(substr(leaf, 2), '/') AS parts) split
            CROSS JOIN LATERAL generate_subscripts(parts, 1) AS positions(n)
            WHERE starts_with(leaf, '/') AND NOT ('' = ANY(parts))
        $$
    """)
    # No historical folder mutation log exists. The timestamp records real registry materialization.
    # Include known archived paths at zero and leave all project rows and their timestamps untouched.
    op.execute("""
        INSERT INTO studio_project_folders
            (id, tenant_id, path, parent_path, updated_at, direct_project_count, subtree_project_count)
        SELECT gen_random_uuid(), p.tenant_id, f.path, f.parent_path, statement_timestamp(),
               count(*) FILTER (WHERE p.deleted_at IS NULL AND p.folder = f.path),
               count(*) FILTER (WHERE p.deleted_at IS NULL)
        FROM studio_projects p CROSS JOIN LATERAL studio_project_folder_chain(p.folder) f
        GROUP BY p.tenant_id, f.path, f.parent_path
    """)
    op.create_index(
        "ix_studio_project_folders_active_children",
        "studio_project_folders",
        ["tenant_id", "parent_path", "path"],
        postgresql_where=sa.text("subtree_project_count > 0"),
    )
    op.execute("""
        CREATE FUNCTION studio_track_project_folder() RETURNS trigger LANGUAGE plpgsql AS $$
        DECLARE
            old_owner uuid;
            new_owner uuid;
            old_leaf text;
            new_leaf text;
            f record;
            visible_count bigint;
            touch_parents text[] := '{}';
            touch boolean;
        BEGIN
            IF TG_OP <> 'INSERT' AND OLD.deleted_at IS NULL THEN
                old_owner := OLD.tenant_id;
                old_leaf := OLD.folder;
            END IF;
            IF TG_OP <> 'DELETE' AND NEW.deleted_at IS NULL THEN
                new_owner := NEW.tenant_id;
                new_leaf := NEW.folder;
            END IF;
            -- A cascading tenant deletion removes the entire registry along with the projects.
            IF TG_OP = 'DELETE' AND NOT EXISTS (SELECT 1 FROM tenants WHERE id = old_owner) THEN
                RETURN NULL;
            END IF;
            -- Net the old/new prefixes before changing counts. A move inside one subtree must not
            -- briefly deactivate it. All writers visit shared rows in the same deepest-first order.
            FOR f IN
                SELECT owner_id, c.path, c.parent_path, sum(step) AS subtree_delta,
                       sum(CASE WHEN leaf = c.path THEN step ELSE 0 END) AS direct_delta
                FROM (VALUES (old_owner, old_leaf, -1), (new_owner, new_leaf, 1)) v(owner_id, leaf, step)
                CROSS JOIN LATERAL studio_project_folder_chain(leaf) c
                GROUP BY owner_id, c.path, c.parent_path
                ORDER BY owner_id, length(c.path) DESC, c.path COLLATE "C"
            LOOP
                touch := f.direct_delta <> 0 OR (f.owner_id::text || f.path) = ANY(touch_parents);
                IF f.subtree_delta = 0 AND NOT touch THEN
                    CONTINUE;
                END IF;
                IF f.subtree_delta > 0 THEN
                    INSERT INTO studio_project_folders
                        (id, tenant_id, path, parent_path, updated_at, direct_project_count, subtree_project_count)
                    VALUES (gen_random_uuid(), f.owner_id, f.path, f.parent_path, clock_timestamp(), 0, 0)
                    ON CONFLICT (tenant_id, path) DO NOTHING;
                END IF;
                UPDATE studio_project_folders AS folder
                SET direct_project_count = folder.direct_project_count + f.direct_delta,
                    subtree_project_count = folder.subtree_project_count + f.subtree_delta,
                    updated_at = CASE WHEN touch
                        THEN greatest(clock_timestamp(), folder.updated_at + interval '1 microsecond')
                        ELSE folder.updated_at END
                WHERE folder.tenant_id = f.owner_id AND folder.path = f.path
                RETURNING folder.subtree_project_count INTO STRICT visible_count;
                IF (visible_count > 0) <> (visible_count - f.subtree_delta > 0) THEN
                    touch_parents := array_append(touch_parents, f.owner_id::text || f.parent_path);
                END IF;
            END LOOP;
            RETURN NULL;
        END $$
    """)
    op.execute("""
        CREATE TRIGGER studio_project_folder_insert_delete AFTER INSERT OR DELETE ON studio_projects
        FOR EACH ROW EXECUTE FUNCTION studio_track_project_folder()
    """)
    op.execute("""
        CREATE TRIGGER studio_project_folder_update AFTER UPDATE OF tenant_id, folder, deleted_at ON studio_projects
        FOR EACH ROW WHEN (OLD.tenant_id IS DISTINCT FROM NEW.tenant_id OR OLD.folder IS DISTINCT FROM NEW.folder
                           OR (OLD.deleted_at IS NULL) <> (NEW.deleted_at IS NULL))
        EXECUTE FUNCTION studio_track_project_folder()
    """)


def downgrade():
    op.execute("DROP TRIGGER studio_project_folder_update ON studio_projects")
    op.execute("DROP TRIGGER studio_project_folder_insert_delete ON studio_projects")
    op.execute("DROP FUNCTION studio_track_project_folder()")
    op.execute("DROP FUNCTION studio_project_folder_chain(text)")
    op.drop_table("studio_project_folders")
