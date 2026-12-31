import hashlib
import json
import os
from unittest.mock import MagicMock

from flask import Flask

from iatoolkit.repositories.database_manager import DatabaseManager
from iatoolkit.repositories.knowledge_wiki_repo import KnowledgeWikiRepo
from iatoolkit.repositories.models import Company, KnowledgeWikiPage
from iatoolkit.services.markdown_wiki_service import MarkdownWikiService
from iatoolkit.services.storage_service import StorageService
from iatoolkit.services.tenant_wiki_service import TenantWikiService


class TestTenantWikiService:
    def setup_method(self):
        self.db_manager = DatabaseManager("sqlite:///:memory:")
        self.db_manager.create_all()
        self.session = self.db_manager.get_session()
        self.company = Company(name="Acme", short_name="acme")
        self.session.add(self.company)
        self.session.commit()

        self.profile_repo = MagicMock()
        self.profile_repo.get_company_by_short_name.return_value = self.company
        self.storage_service = MagicMock(spec=StorageService)
        self.storage = {}
        # Per-key storage metadata. Empty by default, which makes
        # `_file_metadata_unchanged` return False and every page re-parse; tests
        # that need the unchanged-file fast path register an md5 here.
        self.file_metadata = {}

        def upload_bytes(*, company_short_name, storage_key, file_content, mime_type):
            self.storage[storage_key] = bytes(file_content)

        def get_document_content(company_short_name, storage_key):
            if storage_key not in self.storage:
                raise FileNotFoundError(storage_key)
            return self.storage[storage_key]

        def list_files(company_short_name, prefix, extension):
            rows = []
            normalized_prefix = str(prefix or "").strip().strip("/")
            for storage_key in sorted(self.storage.keys()):
                if normalized_prefix and not storage_key.startswith(normalized_prefix):
                    continue
                if extension and not storage_key.endswith(extension):
                    continue
                rows.append({
                    "path": storage_key,
                    "name": os.path.basename(storage_key),
                    "metadata": dict(self.file_metadata.get(storage_key) or {}),
                })
            return rows

        def delete_file(company_short_name, storage_key):
            self.storage.pop(storage_key, None)

        self.storage_service.upload_bytes.side_effect = upload_bytes
        self.storage_service.get_document_content.side_effect = get_document_content
        self.storage_service.list_files.side_effect = list_files
        self.storage_service.delete_file.side_effect = delete_file

        self.markdown_wiki_service = MarkdownWikiService(storage_service=self.storage_service)
        self.repo = KnowledgeWikiRepo(self.db_manager)
        self.service = TenantWikiService(
            profile_repo=self.profile_repo,
            knowledge_wiki_repo=self.repo,
            markdown_wiki_service=self.markdown_wiki_service,
            storage_service=self.storage_service,
        )

    def write_storage(self, storage_key: str, markdown: str):
        self.storage[storage_key] = markdown.encode("utf-8")

    def read_storage(self, storage_key: str) -> str:
        return self.storage[storage_key].decode("utf-8")

    def write_stable_storage(self, storage_key: str, markdown: str):
        """Writes a file that reports an md5, so a later sync takes the fast path."""
        self.write_storage(storage_key, markdown)
        self.file_metadata[storage_key] = {
            "md5_hash": hashlib.md5(markdown.encode("utf-8")).hexdigest(),
        }

    def write_access_manifest(self, root: str, pages: dict, **document):
        self.storage[f"{root}/_access-manifest.json"] = json.dumps(
            {"pages": pages, **document}
        ).encode("utf-8")

    def configure_external_wiki(self, wiki_key: str, root: str, access_control: dict | None = None):
        settings = {"authoring_mode": "external_sync"}
        if access_control is not None:
            settings["access_control"] = access_control
        return self.service.configure_wiki(
            "acme",
            wiki_key=wiki_key,
            name=f"{wiki_key.title()} Wiki",
            root_storage_key=root,
            settings=settings,
        )

    def page_access_tags(self, wiki_id: int, path: str) -> list[str]:
        return list(self.repo.get_page_by_path(wiki_id, path).access_tags or [])

    def test_sync_wiki_imports_markdown_pages_and_generates_indexes(self):
        root = "companies/acme/knowledge_wikis/sales"
        self.write_storage(
            f"{root}/pricing.md",
            "---\ntitle: Pricing\ntags: [sales, pricing]\nsummary: Pricing rules.\n---\n# Pricing\n\nUse approved bands.\n",
        )
        self.write_storage(
            f"{root}/playbooks/discovery.md",
            "# Discovery\n\nAsk about urgency and stakeholders.\n",
        )

        result = self.service.sync_wiki(
            "acme",
            wiki_key="sales",
            root_storage_key=root,
            name="Sales Wiki",
        )

        assert result["status"] == "success"
        assert result["wiki"]["authoring_mode"] == "external_sync"
        assert result["sync"]["pages_seen"] == 2
        assert result["sync"]["pages_indexed"] == 2
        pages = self.repo.list_pages(result["wiki"]["id"])
        assert [page.path for page in pages] == ["playbooks/discovery.md", "pricing.md"]
        pricing = self.repo.get_page_by_path(result["wiki"]["id"], "pricing.md")
        assert pricing.title == "Pricing"
        assert pricing.tags == ["sales", "pricing"]
        # The publisher owns the prefix: a sync writes nothing back to it, and
        # the home is generated from the pages when it is read.
        assert set(self.storage) == {f"{root}/pricing.md", f"{root}/playbooks/discovery.md"}
        home = self.service.get_page("acme", wiki_key="sales", path="/")
        assert "[Pricing](pricing.md)" in home["page"]["markdown"]

    def test_sync_wiki_leaves_a_published_home_and_writes_nothing(self):
        root = "companies/acme/knowledge_wikis/sales"
        home_md = "---\ntitle: Sales\n---\n# Sales\n\nStart at [Pricing](pricing.md).\n"
        self.write_storage(f"{root}/index.md", home_md)
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nApproved bands.\n")
        before = dict(self.storage)

        result = self.service.sync_wiki("acme", wiki_key="sales", root_storage_key=root, name="Sales Wiki")
        self.service.sync_wiki("acme", wiki_key="sales", root_storage_key=root, name="Sales Wiki")

        assert result["status"] == "success"
        assert self.storage == before
        assert self.service.get_page("acme", wiki_key="sales", path="/")["page"]["markdown"] == home_md

    def test_get_index_and_page_return_published_content(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(
            f"{root}/incident-response.md",
            "---\ntitle: Incident Response\nowner: ops\n---\n# Incident Response\n\nEscalate by severity.\n",
        )

        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        index = self.service.get_index("acme", wiki_key="ops")
        root_page = self.service.get_page("acme", wiki_key="ops", path="/")
        page = self.service.get_page("acme", wiki_key="ops", path="incident-response.md")

        assert index["status"] == "success"
        assert index["entries"][0]["title"] == "Incident Response"
        assert "Incident Response" in index["markdown"]
        assert "Incident Response" in index["generated_markdown"]
        assert self.markdown_wiki_service.parse_generic_index(index["generated_markdown"])["entries"][0]["path"] == "incident-response.md"
        assert index["index_path"] == "/"
        # No index.md was published, so the home is the generated one.
        assert index["index_source_path"] == ".iatoolkit/index.md"
        assert root_page["status"] == "success"
        assert root_page["page"]["path"] == "/"
        assert "Incident Response" in root_page["page"]["markdown"]
        assert page["status"] == "success"
        assert page["page"]["frontmatter"]["owner"] == "ops"
        assert page["page"]["body_text"] == "# Incident Response\n\nEscalate by severity."

    def test_sync_wiki_serializes_frontmatter_dates_before_persisting(self):
        root = "companies/acme/knowledge_wikis/legal"
        self.write_storage(
            f"{root}/ai-providers.md",
            "---\n"
            "title: Legal AI Providers\n"
            "review_date: 2026-06-17\n"
            "milestones:\n"
            "  - name: contract-review\n"
            "    due_on: 2026-06-20\n"
            "---\n"
            "# Legal AI Providers\n\nApproved vendor list.\n",
        )

        result = self.service.sync_wiki("acme", wiki_key="legal", root_storage_key=root, name="Legal Wiki")

        assert result["status"] == "success"
        page = self.repo.get_page_by_path(result["wiki"]["id"], "ai-providers.md")
        assert page is not None
        assert page.source_meta["frontmatter"]["review_date"] == "2026-06-17"
        assert page.source_meta["frontmatter"]["milestones"][0]["due_on"] == "2026-06-20"

    def test_get_index_uses_authored_root_when_index_md_exists(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(
            f"{root}/incident-response.md",
            "---\ntitle: Incident Response\nsummary: Escalation guide.\n---\n# Incident Response\n\nEscalate by severity.\n",
        )
        self.write_storage(
            f"{root}/index.md",
            "---\ntitle: Ops Home\nowner: ops\n---\n# Ops Home\n\nStart here before opening a page.\n",
        )

        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")
        index = self.service.get_index("acme", wiki_key="ops")
        root_page = self.service.get_page("acme", wiki_key="ops", path="/")
        index_page = self.service.get_page("acme", wiki_key="ops", path="index.md")
        parsed = self.markdown_wiki_service.parse_generic_index(index["generated_markdown"])

        assert index["status"] == "success"
        assert index["entries"][0]["path"] == "incident-response.md"
        assert "Start here before opening a page." in index["mcp_markdown"]
        assert index["index_path"] == "/"
        assert index["index_source_path"] == "index.md"
        assert "- [Incident Response](incident-response.md) - Escalation guide." in index["generated_markdown"]
        assert parsed["entries"][0]["path"] == "incident-response.md"
        assert root_page["page"]["path"] == "/"
        assert "Start here before opening a page." in root_page["page"]["markdown"]
        assert index_page["page"]["path"] == "index.md"
        assert index_page["page"]["title"] == "Ops Home"
        assert "Start here before opening a page." in index_page["page"]["markdown"]

    def test_get_page_root_uses_filtered_generated_index_when_visibility_is_restricted(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(
            f"{root}/incident-response.md",
            "---\ntitle: Incident Response\nsummary: Escalation guide.\n---\n# Incident Response\n\nEscalate by severity.\n",
        )
        self.write_storage(
            f"{root}/board/compensation.md",
            "---\ntitle: Compensation\nsummary: Board-only.\n---\n# Compensation\n\nRestricted.\n",
        )

        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        root_page = self.service.get_page(
            "acme",
            wiki_key="ops",
            path="/",
            visibility_filter=lambda path: not path.startswith("board/"),
        )

        assert root_page["status"] == "success"
        assert "board/compensation.md" not in root_page["page"]["markdown"]
        assert "Board-only." not in root_page["page"]["markdown"]
        assert "incident-response.md" in root_page["page"]["markdown"]
        assert root_page["page"]["source_storage_key"].endswith("/.iatoolkit/index.md")

    def test_get_page_root_serves_a_home_written_by_hand_whatever_the_visibility(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(
            f"{root}/board/compensation.md",
            "---\ntitle: Compensation\nsummary: Board-only.\n---\n# Compensation\n\nRestricted.\n",
        )
        self.write_storage(
            f"{root}/index.md",
            "---\ntitle: Ops Home\n---\n# Ops Home\n\nSee [Compensation](board/compensation.md).\n",
        )
        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        root_page = self.service.get_page(
            "acme",
            wiki_key="ops",
            path="/",
            visibility_filter=lambda path: not path.startswith("board/"),
        )
        withheld = self.service.get_page(
            "acme",
            wiki_key="ops",
            path="board/compensation.md",
            visibility_filter=lambda path: not path.startswith("board/"),
        )

        # The home is the same for everyone; the restricted page it links to is
        # still withheld when opened.
        assert "# Ops Home" in root_page["page"]["markdown"]
        assert root_page["page"]["source_storage_key"].endswith("/ops/index.md")
        assert withheld["status"] == "error"

    def test_configure_managed_wiki_creates_default_root_index(self):
        result = self.service.configure_wiki(
            "acme",
            wiki_key="handbook",
            name="Handbook",
            description="Company handbook",
            settings={"authoring_mode": "managed"},
        )

        assert result["status"] == "success"
        assert result["wiki"]["authoring_mode"] == "managed"
        assert result["wiki"]["editing_enabled"] is True
        assert self.read_storage("companies/acme/knowledge_wikis/handbook/index.md").startswith("---")

    def test_a_generated_home_that_fell_behind_lists_the_pages_there_are_now(self):
        self.service.configure_wiki("acme", wiki_key="handbook", name="Handbook", description="Company handbook",
                                    settings={"authoring_mode": "managed"})
        self.service.create_page("acme", wiki_key="handbook", path="policies/remote-work", title="Remote Work")
        index_key = "companies/acme/knowledge_wikis/handbook/index.md"
        # A stored generated index that still lists a page that is gone.
        self.write_storage(index_key, "---\ntitle: Handbook\niatoolkit_generated: true\n---\n# Handbook\n\n"
                                      "## Available pages\n\n- [Gone](gone.md)\n")

        home = self.service.get_page("acme", wiki_key="handbook", path="/")

        assert "[Remote Work](policies/remote-work.md)" in home["page"]["markdown"]
        assert "gone.md" not in home["page"]["markdown"]

    def test_several_pages_are_created_writing_the_indexes_once(self, monkeypatch):
        self.service.configure_wiki("acme", wiki_key="handbook", name="Handbook",
                                    settings={"authoring_mode": "managed"})
        written = []
        write = self.service.markdown_wiki_service.write_markdown
        monkeypatch.setattr(self.service.markdown_wiki_service, "write_markdown",
                            lambda company, key, markdown: (written.append(key), write(company, key, markdown))[1])

        result = self.service.create_pages(
            "acme", wiki_key="handbook", home="# Welcome\n\nStart here.\n", edited_by="ana@acme.com",
            pages={"people/leave": "# Leave\n\n15 days.\n", "sales.md": "# Sales\n\nNet of discounts.\n"})

        assert result["status"] == "success" and result["paths"] == ["people/leave.md", "sales.md"]
        root = "companies/acme/knowledge_wikis/handbook"
        assert len(written) == 4 and written.count(f"{root}/index.md") == 1
        assert "15 days." in self.service.get_page("acme", wiki_key="handbook", path="people/leave.md")["page"]["markdown"]
        assert "Start here." in self.service.get_page("acme", wiki_key="handbook", path="/")["page"]["markdown"]

    def test_no_page_is_created_when_one_of_them_cannot_be(self):
        self.service.configure_wiki("acme", wiki_key="handbook", name="Handbook",
                                    settings={"authoring_mode": "managed"})
        self.service.create_page("acme", wiki_key="handbook", path="sales", title="Sales")

        for taken in ("sales.md", "index.md"):
            result = self.service.create_pages("acme", wiki_key="handbook", pages={"new.md": "# New", taken: "# X"})
            assert result["status"] == "error"
        assert self.service.get_page("acme", wiki_key="handbook", path="new.md")["status"] == "error"

    def test_managed_page_crud_updates_storage_and_home_index(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="handbook",
            name="Handbook",
            description="Company handbook",
            settings={"authoring_mode": "managed"},
        )

        created = self.service.create_page(
            "acme",
            wiki_key="handbook",
            path="policies/remote-work",
            title="Remote Work",
        )
        assert created["status"] == "success"
        assert created["page"]["path"] == "policies/remote-work.md"
        assert "[Remote Work](policies/remote-work.md)" in self.read_storage(
            "companies/acme/knowledge_wikis/handbook/index.md"
        )

        saved = self.service.save_page(
            "acme",
            wiki_key="handbook",
            path="policies/remote-work.md",
            markdown="---\ntitle: Remote Work\nsummary: Rules\n---\n# Remote Work\n\nPolicy.\n",
        )
        assert saved["status"] == "success"
        assert "Policy." in saved["page"]["markdown"]

        home_saved = self.service.save_page(
            "acme",
            wiki_key="handbook",
            path="index.md",
            markdown="---\ntitle: Handbook Home\n---\n# Handbook Home\n\nStart here.\n",
        )
        assert home_saved["status"] == "success"
        assert "Handbook Home" in home_saved["page"]["markdown"]

        deleted = self.service.delete_page(
            "acme",
            wiki_key="handbook",
            path="policies/remote-work.md",
        )
        assert deleted["status"] == "success"
        assert "companies/acme/knowledge_wikis/handbook/policies/remote-work.md" not in self.storage

    def create_system_wiki(self):
        return self.service.ensure_system_wiki(
            "acme",
            wiki_key="iatoolkit-memory",
            system_owner="memory",
            name="Memoria",
            description="Company memory",
        )

    def test_ensure_system_wiki_creates_a_managed_wiki_marked_with_its_owner(self):
        result = self.create_system_wiki()

        assert result["status"] == "success"
        assert result["wiki"]["authoring_mode"] == "managed"
        assert result["wiki"]["system_owner"] == "memory"

    def test_ensure_system_wiki_is_idempotent(self):
        first = self.create_system_wiki()
        second = self.create_system_wiki()

        assert second["status"] == "success"
        assert second["wiki"]["id"] == first["wiki"]["id"]

    def test_ensure_system_wiki_never_takes_over_a_tenant_wiki(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="iatoolkit-memory",
            name="Tenant wiki",
            settings={"authoring_mode": "managed"},
        )

        result = self.create_system_wiki()

        assert result["status"] == "error"
        wiki = self.repo.get_wiki_by_key(self.company.id, "iatoolkit-memory")
        assert self.service.wiki_system_owner(wiki) is None

    def test_system_wiki_is_left_out_of_the_generic_wiki_surfaces(self):
        self.create_system_wiki()
        self.service.create_page("acme", wiki_key="iatoolkit-memory", path="despachos", title="Despachos",
                                 markdown="# Despachos\n\nNunca se despacha los viernes.\n")
        self.service.configure_wiki("acme", wiki_key="handbook", name="Handbook",
                                    settings={"authoring_mode": "managed"})

        listed = self.service.list_wikis("acme")
        searched = self.service.search_pages("acme", query="despacha viernes")
        named = self.service.search_pages("acme", wiki_key="iatoolkit-memory", query="despacha viernes")
        read = self.service.get_page("acme", wiki_key="iatoolkit-memory", path="despachos.md")

        assert [wiki["wiki_key"] for wiki in listed["wikis"]] == ["handbook"]
        assert searched["count"] == 0
        assert named["count"] == 0
        assert read["status"] == "error"

    def test_system_wiki_is_reachable_by_its_owner(self):
        self.create_system_wiki()
        self.service.create_page("acme", wiki_key="iatoolkit-memory", path="despachos", title="Despachos",
                                 markdown="# Despachos\n\nNunca se despacha los viernes.\n")

        listed = self.service.list_wikis("acme", include_system=True)
        searched = self.service.search_pages("acme", wiki_key="iatoolkit-memory", query="despacha viernes",
                                             include_system=True)
        read = self.service.get_page("acme", wiki_key="iatoolkit-memory", path="despachos.md",
                                     include_system=True)

        assert [wiki["wiki_key"] for wiki in listed["wikis"]] == ["iatoolkit-memory"]
        assert searched["count"] == 1
        assert read["status"] == "success"

    def test_save_page_with_a_stale_checksum_is_refused_and_keeps_the_newer_content(self):
        self.service.configure_wiki("acme", wiki_key="handbook", name="Handbook",
                                    settings={"authoring_mode": "managed"})
        created = self.service.create_page("acme", wiki_key="handbook", path="pagos", title="Pagos",
                                           markdown="# Pagos\n\n30 días.\n")
        read_checksum = created["page"]["checksum"]
        self.service.save_page("acme", wiki_key="handbook", path="pagos.md",
                               markdown="# Pagos\n\n45 días en la práctica.\n", edited_by="carmen")

        result = self.service.save_page("acme", wiki_key="handbook", path="pagos.md",
                                        markdown="# Pagos\n\n30 días.\n", expected_checksum=read_checksum)

        assert result["status"] == "error"
        assert result["error_code"] == "page_changed"
        assert "45 días" in self.read_storage("companies/acme/knowledge_wikis/handbook/pagos.md")

    def test_save_page_with_the_current_checksum_records_summary_and_metadata(self):
        self.service.configure_wiki("acme", wiki_key="handbook", name="Handbook",
                                    settings={"authoring_mode": "managed"})
        created = self.service.create_page("acme", wiki_key="handbook", path="pagos", title="Pagos",
                                           markdown="# Pagos\n\n30 días.\n")

        result = self.service.save_page(
            "acme", wiki_key="handbook", path="pagos.md", markdown="# Pagos\n\n45 días.\n",
            edited_by="carmen", expected_checksum=created["page"]["checksum"],
            change_summary="Plazo real", revision_metadata={"capture_id": 7},
        )

        assert result["status"] == "success"
        revisions = self.service.list_page_revisions("acme", wiki_key="handbook", path="pagos.md")["revisions"]
        assert revisions[0]["change_summary"] == "Plazo real"
        assert revisions[0]["metadata"] == {"capture_id": 7}
        assert revisions[0]["edited_by"] == "carmen"

    def test_managed_create_page_normalizes_path_and_persists_record(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="playbook",
            name="Playbook",
            settings={"authoring_mode": "managed"},
        )

        result = self.service.create_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery",
            title="Discovery Call",
        )

        assert result["status"] == "success"
        assert result["page"]["path"] == "sales/discovery.md"
        assert self.repo.get_page_by_path(
            self.repo.get_wiki_by_key(self.company.id, "playbook").id,
            "sales/discovery.md",
        )
        assert "companies/acme/knowledge_wikis/playbook/sales/discovery.md" in self.storage

    def test_managed_create_page_rejects_unsafe_path_segments(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="playbook",
            name="Playbook",
            settings={"authoring_mode": "managed"},
        )

        result = self.service.create_page(
            "acme",
            wiki_key="playbook",
            path="sales/../secret.md",
            title="Secret",
        )

        assert result["status"] == "error"
        assert result["error_message"] == "page path is required"

    def test_managed_home_page_becomes_manual_after_edit(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="playbook",
            name="Playbook",
            settings={"authoring_mode": "managed"},
        )

        save_result = self.service.save_page(
            "acme",
            wiki_key="playbook",
            path="index.md",
            markdown="---\ntitle: Playbook Home\n---\n# Playbook Home\n\nCustom intro.\n",
        )
        create_result = self.service.create_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            title="Discovery Call",
        )

        assert save_result["status"] == "success"
        assert create_result["status"] == "success"
        home_markdown = self.read_storage("companies/acme/knowledge_wikis/playbook/index.md")
        assert "Custom intro." in home_markdown
        assert "sales/discovery.md" not in home_markdown
        assert "iatoolkit_generated: false" in home_markdown

    def test_managed_delete_page_removes_record_and_storage_file(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="playbook",
            name="Playbook",
            settings={"authoring_mode": "managed"},
        )
        self.service.create_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            title="Discovery Call",
        )

        result = self.service.delete_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
        )

        wiki = self.repo.get_wiki_by_key(self.company.id, "playbook")
        assert result["status"] == "success"
        assert self.repo.get_page_by_path(wiki.id, "sales/discovery.md") is None
        assert "companies/acme/knowledge_wikis/playbook/sales/discovery.md" not in self.storage

    def test_managed_page_crud_records_revisions(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="playbook",
            name="Playbook",
            settings={"authoring_mode": "managed"},
        )
        self.service.create_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            title="Discovery Call",
            edited_by="editor@acme.com",
        )
        self.service.save_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            markdown="---\ntitle: Discovery Call\nsummary: Updated\n---\n# Discovery Call\n\nUpdated.\n",
            edited_by="editor@acme.com",
        )
        self.service.delete_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            edited_by="editor@acme.com",
        )

        wiki = self.repo.get_wiki_by_key(self.company.id, "playbook")
        revisions = self.repo.list_page_revisions(wiki.id, path="sales/discovery.md")

        assert [revision.action for revision in revisions] == ["delete", "update", "create"]
        assert {revision.edited_by for revision in revisions} == {"editor@acme.com"}
        assert all(revision.checksum for revision in revisions)
        assert "Updated." in revisions[1].markdown

    def test_managed_move_page_updates_storage_record_and_revision(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="playbook",
            name="Playbook",
            settings={"authoring_mode": "managed"},
        )
        self.service.create_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            title="Discovery Call",
        )
        self.service.save_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            markdown="---\ntitle: Discovery Call\nsummary: Updated\n---\n# Discovery Call\n\nUpdated.\n",
            edited_by="editor@acme.com",
        )

        result = self.service.move_page(
            "acme",
            wiki_key="playbook",
            path="sales/discovery.md",
            new_path="revenue/discovery.md",
            title="Revenue Discovery",
            edited_by="editor@acme.com",
        )

        wiki = self.repo.get_wiki_by_key(self.company.id, "playbook")
        page = self.repo.get_page_by_path(wiki.id, "revenue/discovery.md")
        revisions = self.service.list_page_revisions(
            "acme",
            wiki_key="playbook",
            path="revenue/discovery.md",
        )["revisions"]

        assert result["status"] == "success"
        assert result["page"]["path"] == "revenue/discovery.md"
        assert page.title == "Revenue Discovery"
        assert "companies/acme/knowledge_wikis/playbook/sales/discovery.md" not in self.storage
        assert "companies/acme/knowledge_wikis/playbook/revenue/discovery.md" in self.storage
        assert [revision["action"] for revision in revisions] == ["move", "update", "create"]
        assert revisions[0]["previous_path"] == "sales/discovery.md"
        assert revisions[0]["edited_by"] == "editor@acme.com"

    def test_external_wiki_rejects_manual_page_edits(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(f"{root}/runbook.md", "# Runbook\n\nEscalation path.\n")
        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        result = self.service.create_page(
            "acme",
            wiki_key="ops",
            path="new-page.md",
            title="New Page",
        )

        assert result["status"] == "error"
        assert "read-only" in result["error_message"]

    def test_managed_wiki_rejects_storage_refresh(self):
        self.service.configure_wiki(
            "acme",
            wiki_key="handbook",
            name="Handbook",
            settings={"authoring_mode": "managed"},
        )

        result = self.service.sync_wiki(
            "acme",
            wiki_key="handbook",
            root_storage_key="companies/acme/knowledge_wikis/handbook",
        )

        assert result["status"] == "error"
        assert "managed in the GUI" in result["error_message"]

    def test_search_pages_ranks_matching_wiki_content(self):
        root = "companies/acme/knowledge_wikis/sales"
        self.write_storage(
            f"{root}/pricing.md",
            "---\ntitle: Discount Policy\ntags: [pricing]\nsummary: Enterprise discount approvals.\n---\n# Discount Policy\n\nFinance approval is required.\n",
        )
        self.write_storage(
            f"{root}/handoff.md",
            "---\ntitle: Sales Handoff\ntags: [sales]\n---\n# Sales Handoff\n\nSend context to customer success.\n",
        )
        self.service.sync_wiki("acme", wiki_key="sales", root_storage_key=root, name="Sales Wiki")

        result = self.service.search_pages("acme", wiki_key="sales", query="enterprise discount", limit=2)

        assert result["status"] == "success"
        assert result["count"] == 1
        assert result["results"][0]["path"] == "pricing.md"
        assert result["results"][0]["wiki_key"] == "sales"

    def test_search_pages_can_be_scoped_to_allowed_wikis(self):
        sales_root = "companies/acme/knowledge_wikis/sales"
        ops_root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(f"{sales_root}/pricing.md", "# Pricing\n\nEnterprise discount approvals.\n")
        self.write_storage(f"{ops_root}/runbook.md", "# Runbook\n\nIncident escalation path.\n")

        self.service.sync_wiki("acme", wiki_key="sales", root_storage_key=sales_root, name="Sales Wiki")
        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=ops_root, name="Ops Wiki")

        result = self.service.search_pages(
            "acme",
            query="incident escalation",
            allowed_wiki_keys=["ops"],
            limit=5,
        )

        assert result["status"] == "success"
        assert result["count"] == 1
        assert result["results"][0]["wiki_key"] == "ops"

    def test_search_pages_respects_visibility_filter(self):
        root = "companies/acme/knowledge_wikis/company"
        self.write_storage(f"{root}/tech/roadmap.md", "# Roadmap\n\nTech plan.\n")
        self.write_storage(f"{root}/public/intro.md", "# Intro\n\nShared overview.\n")

        self.service.sync_wiki("acme", wiki_key="company", root_storage_key=root, name="Company Wiki")

        result = self.service.search_pages(
            "acme",
            wiki_key="company",
            query="plan overview",
            visibility_filter=lambda path: not path.startswith("tech/"),
            limit=5,
        )

        assert result["status"] == "success"
        assert result["count"] == 1
        assert result["results"][0]["path"] == "public/intro.md"

    def test_search_pages_rejects_unpublished_wiki_scope(self):
        result = self.service.search_pages(
            "acme",
            wiki_key="sales",
            query="discount policy",
            allowed_wiki_keys=["ops"],
            limit=5,
        )

        assert result["status"] == "error"
        assert result["error_message"] == "wiki not exposed to MCP"
        assert result["results"] == []

    def test_get_page_rejects_unpublished_wiki_scope(self):
        result = self.service.get_page(
            "acme",
            wiki_key="sales",
            path="pricing.md",
            allowed_wiki_keys=["ops"],
        )

        assert result["status"] == "error"
        assert result["error_message"] == "wiki not exposed to MCP"

    def test_page_url_points_to_the_viewer_at_the_page_path(self, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://iat.example.com/")

        assert (TenantWikiService.page_url("acme", "kb-integrated", "tech/systems/sg/notas.md")
                == "https://iat.example.com/acme/wiki/kb-integrated/tech/systems/sg/notas.md")
        # The root is the wiki's own folder, so its relative links resolve.
        assert TenantWikiService.page_url("acme", "kb-integrated", "/") == "https://iat.example.com/acme/wiki/kb-integrated/"
        assert (TenantWikiService.page_url("acme", "kb-integrated", "/tech/mi página.md")
                == "https://iat.example.com/acme/wiki/kb-integrated/tech/mi%20p%C3%A1gina.md")

    def test_page_url_falls_back_to_the_request_host(self, monkeypatch):
        monkeypatch.delenv("APP_BASE_URL", raising=False)

        with Flask(__name__).test_request_context(base_url="https://chat.acme.cl"):
            url = TenantWikiService.page_url("acme", "ops", "runbook.md")

        assert url == "https://chat.acme.cl/acme/wiki/ops/runbook.md"

    def test_page_url_is_none_without_a_host(self, monkeypatch):
        # A scheduled job without APP_BASE_URL: no link beats a wrong one.
        monkeypatch.delenv("APP_BASE_URL", raising=False)

        assert TenantWikiService.page_url("acme", "ops", "runbook.md") is None

    def test_search_and_read_carry_the_page_url(self, monkeypatch):
        monkeypatch.setenv("APP_BASE_URL", "https://iat.example.com")
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(f"{root}/runbooks/incidents.md", "# Incidents\n\nEscalate sev1 incidents.\n")
        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        searched = self.service.search_pages("acme", wiki_key="ops", query="sev1 incidents", limit=3)
        read = self.service.get_page("acme", wiki_key="ops", path="runbooks/incidents.md")
        home = self.service.get_page("acme", wiki_key="ops", path="/")

        expected = "https://iat.example.com/acme/wiki/ops/runbooks/incidents.md"
        assert searched["results"][0]["url"] == expected
        assert read["page"]["url"] == expected
        assert home["page"]["url"] == "https://iat.example.com/acme/wiki/ops/"

    def test_system_wiki_pages_get_no_url(self, monkeypatch):
        # The viewer does not open a system wiki, so a link would only 404.
        monkeypatch.setenv("APP_BASE_URL", "https://iat.example.com")
        self.create_system_wiki()
        self.service.create_page("acme", wiki_key="iatoolkit-memory", path="despachos", title="Despachos",
                                 markdown="# Despachos\n\nNunca se despacha los viernes.\n")

        searched = self.service.search_pages("acme", wiki_key="iatoolkit-memory", query="despacha viernes",
                                             include_system=True)
        read = self.service.get_page("acme", wiki_key="iatoolkit-memory", path="despachos.md",
                                     include_system=True)

        assert searched["results"][0]["url"] is None
        assert read["page"]["url"] is None

    def test_lint_reports_missing_metadata_and_broken_internal_links(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(
            f"{root}/runbook.md",
            "# Runbook\n\nFollow [[missing page]] and [legacy](legacy.md).\n",
        )
        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        result = self.service.lint_wikis("acme", wiki_key="ops")

        assert result["status"] == "success"
        issue_types = {issue["issue_type"] for issue in result["issues"]}
        assert "missing_tags" in issue_types
        assert "broken_internal_link" in issue_types

    def test_lint_resolves_relative_markdown_links(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(f"{root}/docs/a.md", "# A\n\nSee [B](b.md).\n")
        self.write_storage(f"{root}/docs/b.md", "# B\n\nTarget.\n")
        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        result = self.service.lint_wikis("acme", wiki_key="ops")

        broken = [
            issue for issue in result["issues"]
            if issue["issue_type"] == "broken_internal_link"
        ]
        assert broken == []

    def test_lint_resolves_parent_relative_markdown_links(self):
        root = "companies/acme/knowledge_wikis/ops"
        self.write_storage(f"{root}/README.md", "# Home\n\nTarget.\n")
        self.write_storage(f"{root}/docs/a.md", "# A\n\nSee [Home](../README.md).\n")
        self.service.sync_wiki("acme", wiki_key="ops", root_storage_key=root, name="Ops Wiki")

        result = self.service.lint_wikis("acme", wiki_key="ops")

        broken = [
            issue for issue in result["issues"]
            if issue["issue_type"] == "broken_internal_link"
        ]
        assert broken == []

    def test_delete_wiki_removes_indexed_records_without_touching_source_markdown(self):
        root = "companies/acme/knowledge_wikis/sales"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nApproved bands.\n")

        sync = self.service.sync_wiki("acme", wiki_key="sales", root_storage_key=root, name="Sales Wiki")
        result = self.service.delete_wiki("acme", wiki_key="sales")

        assert sync["status"] == "success"
        assert result["status"] == "success"
        assert self.repo.list_wikis(self.company.id) == []
        assert self.repo.list_pages(sync["wiki"]["id"]) == []
        assert f"{root}/pricing.md" in self.storage
        assert f"{root}/.iatoolkit/index.md" not in self.storage

    def test_sync_wiki_skips_unchanged_files_on_second_sync(self):
        root = "companies/acme/knowledge_wikis/eng"
        page_md = "---\ntitle: API Guide\ntags: [eng, api]\nsummary: API reference.\n---\n# API Guide\n\nEndpoints and schemas.\n"
        self.write_storage(f"{root}/api-guide.md", page_md)
        self.write_storage(f"{root}/runbook.md", "# Runbook\n\nOn-call procedures.\n")

        original_list_files = self.storage_service.list_files.side_effect

        def list_files_with_metadata(company_short_name, prefix, extension):
            rows = original_list_files(company_short_name, prefix, extension)
            for row in rows:
                row["metadata"] = {"size": 100, "last_modified": "2024-01-15T10:00:00"}
            return rows

        self.storage_service.list_files.side_effect = list_files_with_metadata

        first = self.service.sync_wiki("acme", wiki_key="eng", root_storage_key=root, name="Eng Wiki")
        assert first["status"] == "success"
        assert first["sync"]["pages_seen"] == 2
        assert first["sync"]["pages_indexed"] == 2
        assert first["sync"]["pages_skipped"] == 0

        second = self.service.sync_wiki("acme", wiki_key="eng", root_storage_key=root, name="Eng Wiki")
        assert second["status"] == "success"
        assert second["sync"]["pages_seen"] == 2
        assert second["sync"]["pages_indexed"] == 0
        assert second["sync"]["pages_skipped"] == 2

    def test_sync_wiki_reindexes_changed_file_on_second_sync(self):
        root = "companies/acme/knowledge_wikis/product"
        self.write_storage(f"{root}/intro.md", "# Intro\n\nOverview.\n")
        self.write_storage(f"{root}/guide.md", "# Guide\n\nHow-to.\n")

        original_list_files = self.storage_service.list_files.side_effect

        def list_files_with_metadata(company_short_name, prefix, extension):
            rows = original_list_files(company_short_name, prefix, extension)
            for row in rows:
                row["metadata"] = {"size": 50, "last_modified": "2024-01-15T10:00:00"}
            return rows

        self.storage_service.list_files.side_effect = list_files_with_metadata

        self.service.sync_wiki("acme", wiki_key="product", root_storage_key=root, name="Product Wiki")

        # Change one file: update content + metadata
        self.write_storage(f"{root}/guide.md", "# Guide\n\nUpdated how-to with more detail.\n")

        def list_files_with_updated_metadata(company_short_name, prefix, extension):
            rows = original_list_files(company_short_name, prefix, extension)
            for row in rows:
                path = row["path"]
                if path.endswith("guide.md"):
                    row["metadata"] = {"size": 200, "last_modified": "2024-02-01T12:00:00"}
                else:
                    row["metadata"] = {"size": 50, "last_modified": "2024-01-15T10:00:00"}
            return rows

        self.storage_service.list_files.side_effect = list_files_with_updated_metadata

        second = self.service.sync_wiki("acme", wiki_key="product", root_storage_key=root, name="Product Wiki")
        assert second["status"] == "success"
        assert second["sync"]["pages_seen"] == 2
        assert second["sync"]["pages_indexed"] == 1
        assert second["sync"]["pages_skipped"] == 1

        guide_page = self.repo.get_page_by_path(second["wiki"]["id"], "guide.md")
        assert "Updated how-to" in guide_page.body_text

    # --- access manifest (per-page visibility labels) ------------------------

    def test_sync_wiki_labels_pages_from_access_manifest(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.write_storage(f"{root}/board/comp.md", "# Compensation\n\nRestricted.\n")
        self.write_storage(f"{root}/orphan.md", "# Orphan\n\nNot in the manifest.\n")
        self.write_access_manifest(
            root,
            {
                "pricing.md": ["public", "comercial"],
                "./board/comp.md": ["board"],
                "gone.md": ["public"],
            },
            version="7",
            generated_at="2026-08-11T10:00:00",
        )
        self.configure_external_wiki("kb", root, access_control={"mode": "dry_run"})

        result = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        assert result["status"] == "success"
        wiki_id = result["wiki"]["id"]
        assert self.page_access_tags(wiki_id, "pricing.md") == ["comercial", "public"]
        assert self.page_access_tags(wiki_id, "board/comp.md") == ["board"]
        # No entry in the manifest is a denial, not a default.
        assert self.page_access_tags(wiki_id, "orphan.md") == []

        access = result["sync"]["metadata"]["access_control"]
        assert access["mode"] == "dry_run"
        assert access["manifest_status"] == "loaded"
        assert access["manifest_entries"] == 3
        assert access["manifest_version"] == "7"
        assert access["manifest_generated_at"] == "2026-08-11T10:00:00"
        assert access["pages_without_manifest_entry"] == 1
        assert access["pages_without_manifest_entry_sample"] == ["orphan.md"]
        assert access["manifest_entries_without_page"] == 1
        assert access["manifest_entries_without_page_sample"] == ["gone.md"]

    def test_sync_wiki_relabels_pages_whose_markdown_did_not_change(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_stable_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.write_access_manifest(root, {"pricing.md": ["board"]})
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})
        first = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)
        assert self.page_access_tags(first["wiki"]["id"], "pricing.md") == ["board"]

        # Only the manifest changes. The markdown is byte-identical, so the sync
        # takes the unchanged-file fast path -- which still has to relabel.
        self.write_access_manifest(root, {"pricing.md": ["public"]})
        second = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        assert second["status"] == "success"
        assert second["sync"]["pages_skipped"] == 1
        assert second["sync"]["pages_indexed"] == 0
        assert second["sync"]["metadata"]["access_control"]["pages_relabelled"] == 1
        assert self.page_access_tags(second["wiki"]["id"], "pricing.md") == ["public"]

    def test_sync_wiki_fails_and_touches_nothing_when_required_manifest_is_gone(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.write_access_manifest(root, {"pricing.md": ["board"]})
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})
        first = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)
        wiki_id = first["wiki"]["id"]

        self.storage.pop(f"{root}/_access-manifest.json")
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nRewritten bands.\n")
        result = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        assert result["status"] == "error"
        assert "_access-manifest.json" in result["error_message"]
        assert result["sync"]["status"] == "failed"
        # The corpus is untouched: labels kept, and the new markdown was not
        # indexed either, so nothing is served unlabelled.
        assert self.page_access_tags(wiki_id, "pricing.md") == ["board"]
        assert "Rewritten" not in self.repo.get_page_by_path(wiki_id, "pricing.md").body_text

    def test_sync_wiki_fails_when_required_manifest_is_invalid(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.storage[f"{root}/_access-manifest.json"] = b'{"pages": {}}'
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})

        result = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        assert result["status"] == "error"
        assert "declares no pages" in result["error_message"]
        assert self.repo.get_page_by_path(result["sync"]["wiki_id"], "pricing.md") is None

    def test_sync_wiki_fails_when_manifest_maps_the_same_page_twice(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.write_access_manifest(root, {"pricing.md": ["public"], "./pricing.md": ["board"]})
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})

        result = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        assert result["status"] == "error"
        assert "more than once with different labels" in result["error_message"]

    def test_sync_wiki_without_access_control_ignores_a_missing_manifest(self):
        root = "companies/acme/knowledge_wikis/sales"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")

        result = self.service.sync_wiki("acme", wiki_key="sales", root_storage_key=root)

        assert result["status"] == "success"
        assert self.page_access_tags(result["wiki"]["id"], "pricing.md") == []
        access = result["sync"]["metadata"]["access_control"]
        assert access["mode"] == "off"
        assert access["manifest_status"] == "absent"
        assert "pages_without_manifest_entry" not in access

    def test_sync_wiki_keeps_existing_labels_when_the_manifest_disappears_with_mode_off(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.write_access_manifest(root, {"pricing.md": ["board"]})
        self.configure_external_wiki("kb", root, access_control={"mode": "dry_run"})
        first = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)
        wiki_id = first["wiki"]["id"]

        self.configure_external_wiki("kb", root, access_control={"mode": "off"})
        self.storage.pop(f"{root}/_access-manifest.json")
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nRewritten bands.\n")
        second = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        assert second["status"] == "success"
        assert "Rewritten" in self.repo.get_page_by_path(wiki_id, "pricing.md").body_text
        # No manifest means "leave the labels alone", not "clear them".
        assert self.page_access_tags(wiki_id, "pricing.md") == ["board"]

    def test_access_labels_are_lowercased_deduplicated_and_sorted(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.write_access_manifest(
            root,
            {"pricing.md": [" Public ", "TECH", "tech", ""]},
        )
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})

        result = self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        assert self.page_access_tags(result["wiki"]["id"], "pricing.md") == ["public", "tech"]

    def test_serialized_pages_never_carry_access_labels(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/pricing.md", "---\ntags: [sales]\n---\n# Pricing\n\nBands.\n")
        self.write_access_manifest(root, {"pricing.md": ["board"]})
        # Labels are synced but not enforced: this is about what the payload
        # carries, and enforcement is covered by its own tests.
        self.configure_external_wiki("kb", root, access_control={"mode": "off"})
        self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

        page = self.service.get_page("acme", wiki_key="kb", path="pricing.md")["page"]
        results = self.service.search_pages("acme", wiki_key="kb", query="pricing")["results"]
        index_entry = self.service.get_index("acme", wiki_key="kb")["entries"][0]

        # Editorial tags are part of the payload; visibility labels never are.
        assert page["tags"] == ["sales"]
        assert "access_tags" not in page
        assert "access_tags" not in results[0]
        assert "access_tags" not in index_entry
        assert "board" not in json.dumps(results)

    # --- the filter: labels of the page against labels of the reader ---------

    def setup_labelled_wiki(self, mode: str = "enforce"):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/public/pricing.md", "---\ntitle: Pricing\n---\n# Pricing\n\nBands.\n")
        self.write_storage(f"{root}/board/comp.md", "---\ntitle: Compensation\n---\n# Compensation\n\nPricing of people.\n")
        self.write_storage(f"{root}/loose.md", "---\ntitle: Loose\n---\n# Loose\n\nPricing leftovers.\n")
        self.write_storage(f"{root}/index.md", "---\ntitle: KB Home\n---\n# KB Home\n\nSee [Comp](board/comp.md).\n")
        self.write_access_manifest(
            root,
            {"public/pricing.md": ["public"], "board/comp.md": ["board"]},
        )
        self.configure_external_wiki("kb", root, access_control={"mode": mode})
        return self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)

    def resolver(self, labels):
        return lambda company_short_name, user_identifier: labels

    def teardown_method(self):
        TenantWikiService.clear_access_label_resolver()

    def test_enforce_serves_only_the_pages_whose_labels_the_reader_holds(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        allowed = self.service.get_page("acme", wiki_key="kb", path="public/pricing.md", user_identifier="dcanales")
        denied = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")
        unlabelled = self.service.get_page("acme", wiki_key="kb", path="loose.md", user_identifier="dcanales")

        assert allowed["status"] == "success"
        # A withheld page says so and names what it needs, so the reader can ask
        # for it and a misclassification can be reported.
        assert denied["status"] == "forbidden"
        assert denied["blocked_by"] == "labels"
        assert denied["path"] == "board/comp.md"
        assert denied["required_labels"] == ["board"]
        assert denied["held_labels"] == ["public"]
        assert denied["not_registered"] is False
        # A page the manifest never labelled is unreadable for everyone, which is
        # a classification defect and is reported as one.
        assert unlabelled["status"] == "forbidden"
        assert unlabelled["unlabelled_page"] is True
        assert unlabelled["required_labels"] == []

    def test_reading_one_page_never_loads_the_whole_wiki(self, monkeypatch):
        # Each read used to load every full row of the wiki (bodies included) to
        # check one page's labels; a burst of parallel reads of a large wiki
        # saturated the database. One page now costs one row.
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))
        repo = self.service.knowledge_wiki_repo

        def must_not_run(*args, **kwargs):
            raise AssertionError("a single-page read loaded the whole wiki")

        monkeypatch.setattr(repo, "list_pages", must_not_run)
        monkeypatch.setattr(repo, "list_page_access_tags", must_not_run)

        allowed = self.service.get_page("acme", wiki_key="kb", path="public/pricing.md", user_identifier="dcanales")
        denied = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")
        unlabelled = self.service.get_page("acme", wiki_key="kb", path="loose.md", user_identifier="dcanales")

        assert allowed["status"] == "success"
        assert denied["status"] == "forbidden"
        assert denied["required_labels"] == ["board"]
        assert unlabelled["unlabelled_page"] is True

    def test_the_home_page_index_does_not_load_page_bodies(self, monkeypatch):
        # No index.md written by hand, so the home is generated from the pages.
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/public/pricing.md", "---\ntitle: Pricing\n---\n# Pricing\n\nBands.\n")
        self.write_storage(f"{root}/board/comp.md", "---\ntitle: Compensation\n---\n# Compensation\n")
        self.write_access_manifest(root, {"public/pricing.md": ["public"], "board/comp.md": ["board"]})
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})
        self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))
        repo = self.service.knowledge_wiki_repo
        original = repo.list_pages
        calls = []

        def spy(*args, **kwargs):
            calls.append(kwargs.get("include_body", True))
            return original(*args, **kwargs)

        monkeypatch.setattr(repo, "list_pages", spy)

        home = self.service.get_page("acme", wiki_key="kb", path="/", user_identifier="dcanales")

        assert home["status"] == "success"
        assert "public/pricing.md" in home["page"]["markdown"]
        assert calls and not any(calls)

    def test_enforce_denies_everything_without_an_identity(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver({"public", "board"}))

        page = self.service.get_page("acme", wiki_key="kb", path="public/pricing.md")

        # Nobody knows what this reader holds, so it is not "you lack permission":
        # telling them to request a label would send them to ask for a grant they
        # may already have.
        assert page["status"] == "unavailable"
        assert page["required_labels"] == []

    def test_enforce_denies_everything_when_labels_cannot_be_resolved(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver(None))

        page = self.service.get_page("acme", wiki_key="kb", path="public/pricing.md", user_identifier="dcanales")
        results = self.service.search_pages("acme", wiki_key="kb", query="pricing", user_identifier="dcanales")

        assert page["status"] == "unavailable"
        assert "retry" in page["reason"]
        # Search stays silent: it never claimed the page exists.
        assert results["results"] == []

    def test_enforce_denies_everything_when_no_resolver_is_registered(self):
        self.setup_labelled_wiki()

        page = self.service.get_page("acme", wiki_key="kb", path="public/pricing.md", user_identifier="dcanales")

        assert page["status"] == "unavailable"

    def test_a_resolver_that_raises_denies_instead_of_opening(self):
        self.setup_labelled_wiki()

        def broken(company_short_name, user_identifier):
            raise RuntimeError("access control service is down")

        TenantWikiService.register_access_label_resolver(broken)
        page = self.service.get_page("acme", wiki_key="kb", path="public/pricing.md", user_identifier="dcanales")

        assert page["status"] == "unavailable"

    def test_search_hides_the_existence_of_denied_pages(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        results = self.service.search_pages("acme", wiki_key="kb", query="pricing", user_identifier="dcanales")

        assert [item["path"] for item in results["results"]] == ["public/pricing.md"]
        # Neither the title, the path nor a snippet of a denied page leaks.
        assert "Compensation" not in json.dumps(results)
        assert "board" not in json.dumps(results)

    def test_a_home_written_by_hand_is_the_same_for_every_reader(self, monkeypatch):
        self.setup_labelled_wiki()
        repo = self.service.knowledge_wiki_repo

        def must_not_run(*args, **kwargs):
            raise AssertionError("a home written by hand loaded the wiki's pages")

        monkeypatch.setattr(repo, "list_pages", must_not_run)
        monkeypatch.setattr(repo, "list_page_access_tags", must_not_run)

        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))
        public_reader = self.service.get_page("acme", wiki_key="kb", path="/", user_identifier="dcanales")
        TenantWikiService.register_access_label_resolver(self.resolver({"public", "board"}))
        board_reader = self.service.get_page("acme", wiki_key="kb", path="/", user_identifier="ana")
        as_file = self.service.get_page("acme", wiki_key="kb", path="index.md", user_identifier="dcanales")

        # Not a page of the wiki and carrying no labels: its authors decide what
        # it links to. A linked page the reader may not open says so when opened.
        assert public_reader["status"] == "success"
        assert public_reader["page"]["markdown"] == board_reader["page"]["markdown"]
        assert "board/comp.md" in public_reader["page"]["markdown"]
        assert public_reader["page"]["source_storage_key"].endswith("/kb/index.md")
        assert as_file["page"]["markdown"] == public_reader["page"]["markdown"]

    def test_a_generated_home_lists_only_what_the_reader_may_read(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/public/pricing.md", "---\ntitle: Pricing\n---\n# Pricing\n\nBands.\n")
        self.write_storage(f"{root}/board/comp.md", "---\ntitle: Compensation\nsummary: Board pay bands\n---\n# Compensation\n")
        self.write_access_manifest(root, {"public/pricing.md": ["public"], "board/comp.md": ["board"]})
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})
        self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        home = self.service.get_page("acme", wiki_key="kb", path="/", user_identifier="dcanales")

        # The generated list carries each page's title and summary, so it is
        # built per reader and a withheld page leaks neither.
        assert home["status"] == "success"
        assert "public/pricing.md" in home["page"]["markdown"]
        assert "board/comp.md" not in home["page"]["markdown"]
        assert "Board pay bands" not in home["page"]["markdown"]

    def test_dry_run_serves_everything_and_only_reports(self, caplog):
        self.setup_labelled_wiki(mode="dry_run")
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        with caplog.at_level("INFO"):
            denied = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")
            results = self.service.search_pages("acme", wiki_key="kb", query="pricing", user_identifier="dcanales")

        assert denied["status"] == "success"
        assert {item["path"] for item in results["results"]} == {
            "public/pricing.md", "board/comp.md", "loose.md",
        }
        assert "would deny (dry_run)" in caplog.text

    def test_a_wiki_with_access_control_off_is_untouched(self):
        self.setup_labelled_wiki(mode="off")
        TenantWikiService.register_access_label_resolver(self.resolver(None))

        page = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")
        results = self.service.search_pages("acme", wiki_key="kb", query="pricing", user_identifier="dcanales")

        assert page["status"] == "success"
        assert len(results["results"]) == 3

    def test_labels_compose_with_the_callers_own_filter(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver({"public", "board"}))

        # The reader holds both labels, but the policy filter still excludes board/.
        denied = self.service.get_page(
            "acme",
            wiki_key="kb",
            path="board/comp.md",
            user_identifier="dcanales",
            visibility_filter=lambda path: not path.startswith("board/"),
        )
        allowed = self.service.get_page(
            "acme",
            wiki_key="kb",
            path="public/pricing.md",
            user_identifier="dcanales",
            visibility_filter=lambda path: not path.startswith("board/"),
        )

        # Blocked by the policy path rule, not by a label — so no label is named,
        # because requesting one would not change the outcome.
        assert denied["status"] == "forbidden"
        assert denied["blocked_by"] == "policy"
        assert denied["required_labels"] == []
        assert allowed["status"] == "success"

    def test_the_admin_index_is_never_filtered_by_labels(self):
        result = self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver(None))

        index = self.service.get_index("acme", wiki_key="kb")

        # The operator's view of the wiki: everything, so the panel does not go
        # blank for a wiki under enforcement.
        assert index["status"] == "success"
        assert len(index["entries"]) == 3
        assert result["wiki"]["settings"]["access_control"]["mode"] == "enforce"

    def test_the_visibility_report_counts_what_a_reader_would_see(self):
        self.setup_labelled_wiki()

        report = self.service.access_visibility_report("acme", wiki_key="kb", user_labels={"public"})
        blind = self.service.access_visibility_report("acme", wiki_key="kb", user_labels=None)

        assert report["mode"] == "enforce"
        assert (report["pages"], report["visible"], report["denied"]) == (3, 1, 2)
        assert report["unlabelled"] == 1
        assert report["visible_sample"] == ["public/pricing.md"]
        assert (blind["visible"], blind["denied"]) == (0, 3)

    def test_the_admin_page_viewer_bypasses_labels_explicitly(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver(None))

        as_reader = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")
        as_owner = self.service.get_page(
            "acme",
            wiki_key="kb",
            path="board/comp.md",
            bypass_access_control=True,
        )

        assert as_reader["status"] == "unavailable"
        assert as_owner["status"] == "success"
        assert "Pricing of people" in as_owner["page"]["markdown"]

    # --- switching the mode --------------------------------------------------

    def test_setting_the_mode_touches_nothing_else(self):
        self.setup_labelled_wiki(mode="off")
        before = self.repo.get_wiki_by_key(self.company.id, "kb")
        name_before, root_before = before.name, before.root_storage_key

        result = self.service.set_access_control_mode("acme", wiki_key="kb", mode="dry_run")

        assert result["status"] == "success"
        assert (result["previous_mode"], result["mode"]) == ("off", "dry_run")
        assert (result["pages"], result["labelled"], result["unlabelled"]) == (3, 2, 1)
        assert result["manifest_status"] == "loaded"
        after = self.repo.get_wiki_by_key(self.company.id, "kb")
        # configure_wiki would have renamed it and reset the prefix; this does not.
        assert (after.name, after.root_storage_key) == (name_before, root_before)
        assert after.settings["authoring_mode"] == "external_sync"
        assert after.settings["access_control"]["mode"] == "dry_run"

    def test_the_new_mode_actually_takes_effect(self):
        self.setup_labelled_wiki(mode="off")
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        served = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")
        self.service.set_access_control_mode("acme", wiki_key="kb", mode="enforce")
        denied = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")

        assert served["status"] == "success"
        assert denied["status"] == "forbidden"

    def test_an_unknown_mode_is_refused_rather_than_read_as_off(self):
        self.setup_labelled_wiki(mode="enforce")

        result = self.service.set_access_control_mode("acme", wiki_key="kb", mode="Enforce!")

        assert result["status"] == "error"
        assert "must be one of" in result["error_message"]
        assert self.repo.get_wiki_by_key(self.company.id, "kb").settings["access_control"]["mode"] == "enforce"

    def test_enforcing_a_wiki_with_no_labels_is_refused(self):
        root = "companies/acme/knowledge_wikis/plain"
        self.write_storage(f"{root}/pricing.md", "# Pricing\n\nBands.\n")
        self.configure_external_wiki("plain", root)
        self.service.sync_wiki("acme", wiki_key="plain", root_storage_key=root)

        refused = self.service.set_access_control_mode("acme", wiki_key="plain", mode="enforce")
        forced = self.service.set_access_control_mode(
            "acme",
            wiki_key="plain",
            mode="enforce",
            allow_dark=True,
        )

        assert refused["status"] == "error"
        assert "hide all of it" in refused["error_message"]
        assert forced["status"] == "success"

    def test_raising_the_mode_reports_a_manifest_that_would_break_the_next_sync(self):
        self.setup_labelled_wiki(mode="off")
        self.storage.pop("companies/acme/knowledge_wikis/kb/_access-manifest.json")

        result = self.service.set_access_control_mode("acme", wiki_key="kb", mode="dry_run")

        assert result["status"] == "success"
        assert "the next sync will abort" in result["manifest_status"]

    def test_setting_the_mode_on_a_missing_wiki_errors(self):
        assert self.service.set_access_control_mode("acme", wiki_key="ghost", mode="off") == {
            "status": "error",
            "error_message": "wiki not found",
        }

    def test_the_admin_index_reports_the_access_control_state(self):
        self.setup_labelled_wiki(mode="dry_run")

        access = self.service.get_index("acme", wiki_key="kb")["access_control"]

        assert access["mode"] == "dry_run"
        assert access["manifest"] == "_access-manifest.json"
        assert access["modes"] == ["off", "dry_run", "enforce"]
        assert (access["pages"], access["labelled"], access["unlabelled"]) == (3, 2, 1)

    def test_saving_the_wiki_form_does_not_turn_access_control_off(self):
        self.setup_labelled_wiki(mode="enforce")

        # What the admin form sends when someone edits the name: settings without
        # access_control. Dropping the mode here would silently unprotect the wiki.
        self.service.configure_wiki(
            "acme",
            wiki_key="kb",
            name="KB renamed",
            root_storage_key="companies/acme/knowledge_wikis/kb",
            settings={"publication": "storage", "authoring_mode": "external_sync"},
        )

        wiki = self.repo.get_wiki_by_key(self.company.id, "kb")
        assert wiki.name == "KB renamed"
        assert wiki.settings["access_control"]["mode"] == "enforce"
        assert self.service.wiki_access_control(wiki) == {
            "mode": "enforce",
            "manifest": "_access-manifest.json",
        }

    # --- what a denial tells the reader -------------------------------------

    def test_a_reader_with_no_grant_at_all_is_told_so(self):
        self.setup_labelled_wiki()
        # The access control service answered: this user holds nothing.
        TenantWikiService.register_access_label_resolver(self.resolver(set()))

        denied = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="nuevo")

        assert denied["status"] == "forbidden"
        assert denied["not_registered"] is True
        assert denied["held_labels"] == []
        assert denied["required_labels"] == ["board"]
        assert "no access labels" in denied["reason"]

    def test_a_denial_names_every_label_that_would_open_the_page(self):
        root = "companies/acme/knowledge_wikis/kb"
        self.write_storage(f"{root}/shared.md", "---\ntitle: Shared\n---\n# Shared\n\nTwo areas own this.\n")
        self.write_access_manifest(root, {"shared.md": ["risk", "finance"]})
        self.configure_external_wiki("kb", root, access_control={"mode": "enforce"})
        self.service.sync_wiki("acme", wiki_key="kb", root_storage_key=root)
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        denied = self.service.get_page("acme", wiki_key="kb", path="shared.md", user_identifier="dcanales")

        # Any one of them is enough, so both are offered.
        assert denied["required_labels"] == ["finance", "risk"]

    def test_a_denial_carries_no_content_of_the_page(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        denied = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")

        # Existence and the label needed, nothing else: no title, no summary, no
        # body, and no trace of the words in the page.
        assert set(denied) == {
            "status", "reason", "blocked_by", "wiki", "wiki_key", "path",
            "required_labels", "held_labels", "not_registered",
        }
        assert "Compensation" not in json.dumps(denied)
        assert "Pricing of people" not in json.dumps(denied)

    def test_a_page_that_does_not_exist_still_says_not_found(self):
        self.setup_labelled_wiki()
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        missing = self.service.get_page("acme", wiki_key="kb", path="board/nope.md", user_identifier="dcanales")

        # The distinction is the point: 'forbidden' means it exists.
        assert missing == {"status": "error", "error_message": "page not found"}

    def test_dry_run_never_answers_forbidden(self):
        self.setup_labelled_wiki(mode="dry_run")
        TenantWikiService.register_access_label_resolver(self.resolver({"public"}))

        served = self.service.get_page("acme", wiki_key="kb", path="board/comp.md", user_identifier="dcanales")

        assert served["status"] == "success"
        assert "Pricing of people" in served["page"]["markdown"]


class TestWikiPageIndex:
    """Fase 1: the page search index (iat_knowledge_wiki_page_index)."""

    setup_method = TestTenantWikiService.setup_method
    write_storage = TestTenantWikiService.write_storage

    def sync_two_pages(self):
        root = "companies/acme/knowledge_wikis/sales"
        self.write_storage(f"{root}/pricing.md", "# Discount Policy\n\nEnterprise discount approvals.\n")
        self.write_storage(f"{root}/handoff.md", "# Sales Handoff\n\nSend context to customer success.\n")
        self.service.sync_wiki("acme", wiki_key="sales", root_storage_key=root, name="Sales Wiki")
        return {page.path: page for page in self.session.query(KnowledgeWikiPage).all()}

    def test_every_written_page_gets_its_search_text_and_a_change_clears_the_embedding(self):
        from iatoolkit.repositories.models import KnowledgeWikiPageIndex

        pages = self.sync_two_pages()
        row = self.session.query(KnowledgeWikiPageIndex).filter_by(page_id=pages["pricing.md"].id).one()
        assert "Enterprise discount approvals." in row.search_text and row.embedding is None

        row.embedding, row.embedded_hash = [0.1, 0.2], row.content_hash
        self.session.commit()
        same = self.service.knowledge_wiki_repo.index_page(pages["pricing.md"])
        assert same.embedded_hash == row.content_hash

        pages["pricing.md"].body_text = "Approvals over 20% go to finance."
        changed = self.service.knowledge_wiki_repo.save_page(pages["pricing.md"])
        row = self.session.query(KnowledgeWikiPageIndex).filter_by(page_id=changed.id).one()
        assert row.embedding is None and row.embedded_hash is None

    def test_the_refresh_embeds_what_changed_and_backfills_old_pages(self):
        from iatoolkit.repositories.models import KnowledgeWikiPageIndex
        from iatoolkit.services.wiki_page_index_service import WikiPageIndexService

        self.sync_two_pages()
        self.session.query(KnowledgeWikiPageIndex).delete()  # pages from before the index
        self.session.commit()
        embeddings = MagicMock()
        embeddings.embed_text.return_value = [0.5, 0.5]
        profile = MagicMock()
        profile.get_company_by_id.return_value = self.company

        result = WikiPageIndexService(self.service.knowledge_wiki_repo, embeddings, profile).refresh()

        assert result["backfilled"] == 2 and result["embedded"] == 2 and result["failed"] == []
        assert self.service.knowledge_wiki_repo.list_pages_to_embed() == []

    def test_on_postgres_the_index_ranks_and_the_visibility_still_filters(self, monkeypatch):
        pages = self.sync_two_pages()
        repo = self.service.knowledge_wiki_repo
        monkeypatch.setattr(repo, "is_postgres", lambda: True)
        monkeypatch.setattr(repo, "hybrid_search_pages", lambda wiki_ids, query, embedding, candidates=40, audience_keys=None: [
            (pages["handoff.md"].id, 0.03), (pages["pricing.md"].id, 0.02)])
        index = MagicMock()
        index.query_embedding.return_value = [0.1]
        monkeypatch.setattr(type(self.service), "page_index_service", property(lambda self: index))

        ranked = self.service.search_pages("acme", wiki_key="sales", query="anything", limit=5)
        hidden = self.service.search_pages("acme", wiki_key="sales", query="anything", limit=5,
                                           visibility_filter=lambda path: path != "handoff.md")

        assert [r["path"] for r in ranked["results"]] == ["handoff.md", "pricing.md"]
        assert [r["path"] for r in hidden["results"]] == ["pricing.md"]

    def test_a_failing_index_falls_back_to_the_scan(self, monkeypatch):
        self.sync_two_pages()
        repo = self.service.knowledge_wiki_repo
        monkeypatch.setattr(repo, "is_postgres", lambda: True)

        def broken(*args, **kwargs):
            raise RuntimeError("no index")

        monkeypatch.setattr(repo, "hybrid_search_pages", broken)
        index = MagicMock()
        index.query_embedding.return_value = None
        monkeypatch.setattr(type(self.service), "page_index_service", property(lambda self: index))

        result = self.service.search_pages("acme", wiki_key="sales", query="enterprise discount", limit=5)

        assert [r["path"] for r in result["results"]] == ["pricing.md"]

    def test_a_timed_out_index_search_answers_busy_and_does_not_scan(self, monkeypatch):
        """SOP-654: under a burst the scan of every page would only add load."""
        from iatoolkit.repositories.knowledge_wiki_repo import WikiSearchTimeout

        self.sync_two_pages()
        repo = self.service.knowledge_wiki_repo
        monkeypatch.setattr(repo, "is_postgres", lambda: True)

        def timed_out(*args, **kwargs):
            raise WikiSearchTimeout("slow")

        monkeypatch.setattr(repo, "hybrid_search_pages", timed_out)
        scanned = MagicMock(side_effect=AssertionError("must not scan"))
        monkeypatch.setattr(repo, "list_pages", scanned)
        index = MagicMock()
        index.query_embedding.return_value = None
        monkeypatch.setattr(type(self.service), "page_index_service", property(lambda self: index))

        result = self.service.search_pages("acme", wiki_key="sales", query="enterprise discount", limit=5)

        assert result["status"] == "error" and result["results"] == []
        assert "busy" in result["error_message"]
        scanned.assert_not_called()
