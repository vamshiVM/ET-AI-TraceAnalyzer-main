"""The Postgres-backed knowledge base against a real database (skipped without TEST_DATABASE_URL).

Writes through KnowledgeBaseStore, then checks that a separate driver instance and
a read-only agent workspace see the same stored pages, since the writing runtime
and every read-only agent lane share one namespace. Also checks that concurrent
writers and concurrent project startups don't lose data or race on table
creation. Everything runs in a throwaway schema that is dropped afterwards.
"""

import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import psycopg
from psycopg import sql
import pytest

from andromeda.tools.vfs_filesystem import PostgresFilesystemDriver
from andromeda.workspace import PostgresVFSSettings, WorkspacePolicy, WorkspaceSession

from src.tools.tool import KnowledgeBaseStore


requires_postgres = pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL"),
    reason="TEST_DATABASE_URL is required for PostgreSQL integration",
)


@requires_postgres
def test_kb_round_trips_through_postgres_vfs():
    database_url = os.environ["TEST_DATABASE_URL"]
    schema = f"kb_vfs_{uuid4().hex}"
    namespace = f"kb:test-{uuid4()}"

    with psycopg.connect(database_url) as setup:
        setup.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        setup.commit()

    def scoped_connect():
        connection = psycopg.connect(database_url)
        connection.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        return connection

    signature = "TOOL/grep_file/timed out after <N>s"
    try:
        driver = PostgresFilesystemDriver(
            connection_factory=scoped_connect,
            namespace_key=namespace,
            ensure_schema=True,
        )
        store = KnowledgeBaseStore(driver)

        created = store.add_page(
            slug="timeout",
            title="Timeout",
            signatures=[signature],
            issue_number=7,
            status="open",
            tags="timeout, io",
            body="The tool timed out.",
            summary="Timeout summary",
            repo_url="https://github.com/example/repo",
            issue_url="https://github.com/example/repo/issues/7",
        )
        assert created["status"] == "created"
        assert created["page"] == "pages/timeout.md"

        records = store.page_records()
        assert len(records) == 1 and records[0]["signature"] == signature
        assert store.lookup_exact(signature) is not None
        assert store.find_by_signature(signature) is not None

        updated = store.update_page(signature=signature, status="fixed")
        assert updated["status"] == "updated"
        assert store.page_records()[0]["status"] == "fixed"

        # A separate driver instance on the same DB namespace (as another lane or
        # process would use) sees the persisted, updated bytes.
        reader = PostgresFilesystemDriver(
            connection_factory=scoped_connect,
            namespace_key=namespace,
        )
        persisted = reader.read("/pages/timeout.md").content
        assert "The tool timed out." in persisted
        assert "status: fixed" in persisted

        # The read-only agent session exposes the VFS read tools over the same store.
        with WorkspaceSession.create(
            backend="postgres_vfs",
            settings=PostgresVFSSettings(driver=driver),
            policy=WorkspacePolicy(read_only=True),
        ) as session:
            tool_names = set(session.tools())
            assert {"read_file", "grep_file"} <= tool_names
            assert not tool_names & {
                "write_file", "edit_file", "append_to_file", "apply_patch",
                "create_directory", "delete_file_or_directory",
            }
            with pytest.raises(PermissionError):
                session.provider_state.filesystem_driver.write("/pages/timeout.md", "tampered")
    finally:
        with psycopg.connect(database_url) as cleanup:
            cleanup.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            cleanup.commit()


@requires_postgres
def test_kb_driver_setup_tolerates_concurrent_projects():
    """Several projects starting together on a fresh database must not race on DDL."""

    from src import main

    database_url = os.environ["TEST_DATABASE_URL"]
    schema = f"kb_vfs_{uuid4().hex}"
    with psycopg.connect(database_url) as setup:
        setup.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        setup.commit()
    scoped_url = f"{database_url}{'&' if '?' in database_url else '?'}options=-c%20search_path%3D{schema}"
    workers = 8
    barrier = Barrier(workers)

    def build(index):
        barrier.wait(timeout=30)
        settings = SimpleNamespace(database_url=scoped_url, project_key=f"project-{index}")
        return main._build_kb_driver(settings).namespace_key

    try:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            assert sorted(pool.map(build, range(workers))) == [f"kb:project-{i}" for i in range(workers)]
    finally:
        with psycopg.connect(database_url) as cleanup:
            cleanup.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            cleanup.commit()


@requires_postgres
def test_concurrent_add_page_keeps_every_index_entry():
    """Separate runtimes writing one KB namespace must not lose index entries.

    Independent stores share one Postgres namespace, as separate AgentCore jobs
    would, and each adds a distinct page at the same instant. The namespace advisory lock must
    serialize every read-modify-write so all pages AND all index entries survive
    — without it, concurrent index rewrites drop entries.
    """

    database_url = os.environ["TEST_DATABASE_URL"]
    schema = f"kb_vfs_{uuid4().hex}"
    namespace = f"kb:test-{uuid4()}"
    workers = 8

    with psycopg.connect(database_url) as setup:
        setup.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        setup.commit()

    def scoped_connect():
        connection = psycopg.connect(database_url)
        connection.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
        return connection

    try:
        # Create tables + namespace once so the worker drivers don't race on DDL.
        PostgresFilesystemDriver(
            connection_factory=scoped_connect,
            namespace_key=namespace,
            ensure_schema=True,
        )

        barrier = Barrier(workers)

        def add(index: int) -> str:
            store = KnowledgeBaseStore(
                PostgresFilesystemDriver(
                    connection_factory=scoped_connect,
                    namespace_key=namespace,
                )
            )
            barrier.wait(timeout=30)  # release all writers together for max contention
            return store.add_page(
                slug=f"page-{index}",
                title=f"Page {index}",
                signatures=[f"TOOL/op{index}/failure number {index}"],
                issue_number=index + 1,
                status="open",
                tags="concurrency",
                body=f"Body {index}",
                summary=f"Summary {index}",
                repo_url="https://github.com/example/repo",
                issue_url=f"https://github.com/example/repo/issues/{index + 1}",
            )["page"]

        with ThreadPoolExecutor(max_workers=workers) as pool:
            pages = sorted(pool.map(add, range(workers)))

        assert len(pages) == workers

        reader = PostgresFilesystemDriver(
            connection_factory=scoped_connect,
            namespace_key=namespace,
        )
        store = KnowledgeBaseStore(reader)
        assert len(store.page_records()) == workers  # every page file persisted
        index = reader.read("/index.md").content
        for page in pages:  # ...and every one is still listed in the shared index
            assert page in index, f"{page} missing from index.md"
    finally:
        with psycopg.connect(database_url) as cleanup:
            cleanup.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
            cleanup.commit()
