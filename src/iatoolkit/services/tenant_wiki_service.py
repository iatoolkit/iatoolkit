# Copyright (c) 2024 Fernando Libedinsky
# Product: IAToolkit
#
# IAToolkit is open source software.

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import unicodedata
from datetime import datetime
from pathlib import PurePosixPath
from typing import Any, Callable
from urllib.parse import quote

from flask import has_request_context, request
from injector import inject

from iatoolkit.repositories.knowledge_wiki_repo import KnowledgeWikiRepo, WikiSearchTimeout
from iatoolkit.repositories.models import (
    Company,
    KnowledgeWiki,
    KnowledgeWikiPage,
    KnowledgeWikiPageRevision,
    KnowledgeWikiPageStatus,
    KnowledgeWikiStatus,
    KnowledgeWikiSyncStatus,
)
from iatoolkit.repositories.profile_repo import ProfileRepo
from iatoolkit.services.markdown_wiki_service import MarkdownWikiService
from iatoolkit.services.storage_service import StorageService
from iatoolkit.common import access


class TenantWikiService:
    GENERATED_FOLDER = ".iatoolkit"
    INDEX_FILENAME = "index.md"
    AUTHORING_MODE_MANAGED = "managed"
    AUTHORING_MODE_EXTERNAL_SYNC = "external_sync"
    ROOT_INDEX_GENERATED_FLAG = "iatoolkit_generated"

    # A system wiki belongs to a platform feature (Memoria) rather than to the
    # tenant's own knowledge: it is written through that feature and managed from
    # its screen, so the generic wiki surfaces (module listing, wiki tools, MCP
    # exposure) leave it out. The setting names the owning feature.
    SYSTEM_OWNER_SETTING = "system_owner"

    # What `save_page` answers when `expected_checksum` no longer matches: the
    # page was saved by someone else since the caller read it.
    ERROR_PAGE_CHANGED = "page_changed"

    # Upper bound for the page listings that back the index, the generated index,
    # search and lint. It is a guard against an unbounded query, not a product
    # limit: a corpus that reaches it is silently truncated, which reads as
    # "the page does not exist" and, once access control is on, is
    # indistinguishable from "you may not see it".
    MAX_PAGES = 5000

    # Per-page visibility labels for a wiki published from outside IAToolkit.
    # The manifest at the root of the wiki's storage prefix is authoritative for
    # the whole corpus and is regenerated on every publish; page frontmatter is
    # never consulted, so an author cannot widen their own page's audience.
    ACCESS_MANIFEST_FILENAME = "_access-manifest.json"
    ACCESS_MODE_OFF = "off"
    ACCESS_MODE_DRY_RUN = "dry_run"
    ACCESS_MODE_ENFORCE = "enforce"
    ACCESS_MODES = (ACCESS_MODE_OFF, ACCESS_MODE_DRY_RUN, ACCESS_MODE_ENFORCE)

    # What a withheld page answers with, instead of "not found".
    ACCESS_STATUS_FORBIDDEN = "forbidden"
    ACCESS_STATUS_UNAVAILABLE = "unavailable"

    # Resolves the visibility labels one user holds. Registered by the edition
    # that knows where they come from -- the core has no business calling a
    # tenant's access control service -- and left unset in the community edition,
    # where a wiki with access control on therefore denies everything rather than
    # falling open.
    _access_label_resolver = None

    @inject
    def __init__(
        self,
        profile_repo: ProfileRepo,
        knowledge_wiki_repo: KnowledgeWikiRepo,
        markdown_wiki_service: MarkdownWikiService,
        storage_service: StorageService,
    ):
        self.profile_repo = profile_repo
        self.knowledge_wiki_repo = knowledge_wiki_repo
        self.markdown_wiki_service = markdown_wiki_service
        self.storage_service = storage_service

    @classmethod
    def normalize_wiki_key(cls, value: str) -> str:
        candidate = re.sub(r"[^a-zA-Z0-9._-]+", "-", str(value or "").strip().lower()).strip("-._")
        return candidate[:80]

    @classmethod
    def default_root_storage_key(cls, company_short_name: str, wiki_key: str) -> str:
        return f"companies/{company_short_name}/knowledge_wikis/{cls.normalize_wiki_key(wiki_key)}"

    @classmethod
    def normalize_authoring_mode(cls, value: str | None) -> str:
        normalized = str(value or "").strip().lower()
        if normalized == cls.AUTHORING_MODE_EXTERNAL_SYNC:
            return cls.AUTHORING_MODE_EXTERNAL_SYNC
        return cls.AUTHORING_MODE_MANAGED

    @classmethod
    def wiki_system_owner(cls, wiki: KnowledgeWiki | None) -> str | None:
        if wiki is None:
            return None
        settings = wiki.settings if isinstance(wiki.settings, dict) else {}
        owner = str(settings.get(cls.SYSTEM_OWNER_SETTING) or "").strip()
        return owner or None

    @classmethod
    def is_system_wiki(cls, wiki: KnowledgeWiki | None) -> bool:
        return cls.wiki_system_owner(wiki) is not None

    # The level over the company a person needs to read a system wiki in the
    # browser viewer, by owning feature (BL-014: Memoria's wiki for those who
    # administer the company). Only the viewer asks: the wiki tools, MCP
    # resources and reader links keep leaving system wikis out.
    _system_wiki_reader_levels: dict[str, int] = {}

    @classmethod
    def register_system_wiki_readers(cls, system_owner: str, level: int) -> None:
        owner = str(system_owner or "").strip()
        if owner:
            cls._system_wiki_reader_levels[owner] = int(level)

    def viewer_may_read_system_wiki(self, company_short_name: str, wiki_key: str, user_identifier: str | None) -> bool:
        """Whether this person may open this system wiki in the viewer; False for a wiki that is not a system wiki."""
        if not user_identifier:
            return False
        company = self._get_company(company_short_name)
        if not company:
            return False
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        owner = self.wiki_system_owner(wiki)
        level = self._system_wiki_reader_levels.get(owner) if owner else None
        return level is not None and access.can(company_short_name, user_identifier, level, "company")

    def ensure_system_wiki(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        system_owner: str,
        name: str,
        description: str | None = None,
    ) -> dict:
        """
        Returns the managed wiki a platform feature writes into, creating it on
        first use. Idempotent. A tenant wiki that already uses `wiki_key` is
        never taken over: the call fails instead, so the feature cannot silently
        start writing into (and hiding) the tenant's own content.
        """
        owner = str(system_owner or "").strip()
        if not owner:
            return {"status": "error", "error_message": "system_owner is required"}
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        normalized_key = self.normalize_wiki_key(wiki_key)
        if not normalized_key:
            return {"status": "error", "error_message": "wiki_key is required"}
        existing = self.knowledge_wiki_repo.get_wiki_by_key(company.id, normalized_key)
        if existing is not None:
            if self.wiki_system_owner(existing) != owner:
                return {
                    "status": "error",
                    "error_message": f"wiki '{normalized_key}' already exists and is not owned by {owner}",
                }
            return {"status": "success", "wiki": self.serialize_wiki(existing)}
        return self.configure_wiki(
            company_short_name,
            wiki_key=normalized_key,
            name=name,
            description=description,
            settings={
                "authoring_mode": self.AUTHORING_MODE_MANAGED,
                self.SYSTEM_OWNER_SETTING: owner,
            },
        )

    def wiki_authoring_mode(self, wiki: KnowledgeWiki | None) -> str:
        if wiki is None:
            return self.AUTHORING_MODE_MANAGED
        settings = wiki.settings if isinstance(wiki.settings, dict) else {}
        configured = settings.get("authoring_mode")
        if configured:
            return self.normalize_authoring_mode(configured)
        if wiki.last_synced_at:
            return self.AUTHORING_MODE_EXTERNAL_SYNC
        return self.AUTHORING_MODE_MANAGED

    @classmethod
    def normalize_access_mode(cls, value: str | None) -> str:
        normalized = str(value or "").strip().lower()
        return normalized if normalized in cls.ACCESS_MODES else cls.ACCESS_MODE_OFF

    def wiki_access_control(self, wiki: KnowledgeWiki | None) -> dict:
        """
        Resolves the per-wiki access control block from `settings`.

        Absent or malformed reads as mode 'off', so every wiki that exists today
        keeps its current behaviour until someone opts it in.
        """
        settings = wiki.settings if isinstance(wiki, KnowledgeWiki) and isinstance(wiki.settings, dict) else {}
        block = settings.get("access_control")
        if not isinstance(block, dict):
            block = {}
        manifest = str(block.get("manifest") or "").strip() or self.ACCESS_MANIFEST_FILENAME
        return {
            "mode": self.normalize_access_mode(block.get("mode")),
            "manifest": manifest,
        }

    @classmethod
    def register_access_label_resolver(cls, resolver: Callable[[str, str | None], Any]) -> None:
        """
        Registers `resolver(company_short_name, user_identifier) -> set | None`,
        where None means the labels could not be determined and every labelled
        page is denied.
        """
        cls._access_label_resolver = resolver

    @classmethod
    def clear_access_label_resolver(cls) -> None:
        cls._access_label_resolver = None

    @classmethod
    def denial_event_metadata(cls, payload: Any) -> dict | None:
        """
        Turns a withheld-page answer into what is worth recording about it, or
        None when the payload is not one.

        Lives next to the payload it reads, so whoever changes the shape of a
        denial changes this in the same edit. Callers decide how to store it: the
        point of recording denials is to find pages classified more strictly than
        they should be, without waiting for someone to complain.
        """
        if not isinstance(payload, dict):
            return None
        status = str(payload.get("status") or "").strip().lower()
        if status not in {cls.ACCESS_STATUS_FORBIDDEN, cls.ACCESS_STATUS_UNAVAILABLE}:
            return None
        if not payload.get("path") or "blocked_by" not in payload:
            # Some other subsystem's 'forbidden', not a wiki page decision.
            return None

        return {
            "reason": str(payload.get("reason") or "").strip() or None,
            "metadata": {
                "access_denial": {
                    "status": status,
                    "blocked_by": payload.get("blocked_by"),
                    "wiki_key": payload.get("wiki_key"),
                    "path": payload.get("path"),
                    "required_labels": list(payload.get("required_labels") or []),
                    "held_labels": list(payload.get("held_labels") or []),
                    "not_registered": bool(payload.get("not_registered")),
                    "unlabelled_page": bool(payload.get("unlabelled_page")),
                }
            },
        }

    @classmethod
    def page_is_visible(cls, access_tags: Any, user_labels: Any) -> bool:
        """
        The visibility rule, in one place: a page is visible when its labels
        intersect the labels the reader holds.

        Fail-closed at both ends. A page with no labels is denied, and a reader
        whose labels could not be resolved (None) or who holds none is denied
        everything: 'public' is an explicit label, never the absence of one.
        """
        if user_labels is None:
            return False
        page_labels = cls._comparable_labels(access_tags)
        if not page_labels:
            return False
        return not page_labels.isdisjoint(cls._comparable_labels(user_labels))

    @staticmethod
    def _comparable_labels(value: Any) -> set[str]:
        if isinstance(value, str):
            value = [value]
        if not isinstance(value, (list, tuple, set, frozenset)):
            return set()
        return {str(label).strip().lower() for label in value if str(label or "").strip()}

    def configure_wiki(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        name: str | None = None,
        description: str | None = None,
        root_storage_key: str | None = None,
        status: str = "published",
        settings: dict | None = None,
    ) -> dict:
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        normalized_key = self.normalize_wiki_key(wiki_key)
        if not normalized_key:
            return {"status": "error", "error_message": "wiki_key is required"}
        wiki_status = self._normalize_wiki_status(status)
        existing = self.knowledge_wiki_repo.get_wiki_by_key(company.id, normalized_key)
        normalized_settings = self._normalize_wiki_settings(
            settings,
            existing_settings=existing.settings if existing else None,
            default_authoring_mode=self.AUTHORING_MODE_MANAGED,
        )
        wiki = self.knowledge_wiki_repo.create_or_update_wiki(
            company_id=company.id,
            wiki_key=normalized_key,
            name=str(name or normalized_key).strip(),
            description=str(description or "").strip() or None,
            root_storage_key=self._normalize_root_storage_key(
                root_storage_key or self.default_root_storage_key(company_short_name, normalized_key)
            ),
            status=wiki_status,
            settings=normalized_settings,
        )
        if self.wiki_authoring_mode(wiki) == self.AUTHORING_MODE_MANAGED:
            self._ensure_root_index(
                company_short_name,
                wiki,
                entries=self._page_entries(wiki),
                force=False,
            )
        return {"status": "success", "wiki": self.serialize_wiki(wiki)}

    def list_wikis(
        self,
        company_short_name: str,
        *,
        include_archived: bool = False,
        include_system: bool = False,
    ) -> dict:
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "wikis": [], "error_message": "company not found"}
        wikis = self.knowledge_wiki_repo.list_wikis(company.id, include_archived=include_archived)
        if not include_system:
            wikis = [wiki for wiki in wikis if not self.is_system_wiki(wiki)]
        return {"status": "success", "wikis": [self.serialize_wiki(wiki) for wiki in wikis]}

    def delete_wiki(self, company_short_name: str, *, wiki_key: str) -> dict:
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        normalized_key = self.normalize_wiki_key(wiki_key)
        if not normalized_key:
            return {"status": "error", "error_message": "wiki_key is required"}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, normalized_key)
        if not wiki:
            return {"status": "error", "error_message": "wiki not found"}
        if self.is_system_wiki(wiki):
            # Owned by a platform feature (Memoria): deleting it from the wiki
            # module would erase the company's memory as a side effect.
            return {"status": "error", "error_message": "wiki not found"}

        generated_index_key = self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.GENERATED_FOLDER,
            self.INDEX_FILENAME,
        )
        try:
            self.markdown_wiki_service.delete_markdown(company_short_name, generated_index_key)
        except Exception:
            pass

        self.knowledge_wiki_repo.delete_wiki(company.id, normalized_key)
        return {
            "status": "success",
            "wiki_key": normalized_key,
            "root_storage_key": wiki.root_storage_key,
        }

    def sync_wiki(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        root_storage_key: str | None = None,
        name: str | None = None,
        description: str | None = None,
    ) -> dict:
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        wiki = self._get_or_create_wiki(
            company,
            company_short_name=company_short_name,
            wiki_key=wiki_key,
            root_storage_key=root_storage_key,
            name=name,
            description=description,
        )
        if not wiki:
            return {"status": "error", "error_message": "wiki_key is required"}
        if self.wiki_authoring_mode(wiki) != self.AUTHORING_MODE_EXTERNAL_SYNC:
            return {
                "status": "error",
                "error_message": "wiki is managed in the GUI and cannot be refreshed from storage",
            }

        access_control = self.wiki_access_control(wiki)
        sync_started_at = datetime.now()
        run = self.knowledge_wiki_repo.create_sync_run(
            company_id=company.id,
            wiki_id=wiki.id,
            metadata_json={"root_storage_key": wiki.root_storage_key},
        )
        errors = []
        seen_paths: set[str] = set()
        indexed = 0
        failed = 0
        skipped = 0
        relabelled = 0

        try:
            # Read before anything is written: when the manifest is required and
            # unusable this raises, the run is marked failed and no page is
            # touched, so the previously synced corpus stays served instead of
            # every page silently losing its labels.
            access_manifest, access_manifest_meta = self._load_access_manifest(
                company_short_name,
                wiki,
                access_control,
            )
            files = self.storage_service.list_files(
                company_short_name,
                prefix=wiki.root_storage_key,
                extension=".md",
            )
            source_files = [
                item for item in files
                if self._is_source_markdown_file(wiki.root_storage_key, str(item.get("path") or ""))
            ]
            for item in source_files:
                storage_key = str(item.get("path") or "").strip()
                current_metadata = item.get("metadata") if isinstance(item.get("metadata"), dict) else {}
                relative_path = self._relative_path(wiki.root_storage_key, storage_key)
                access_tags = self._manifest_access_tags(access_manifest, relative_path)
                existing_page = self.knowledge_wiki_repo.get_page_by_path(wiki.id, relative_path)
                if existing_page and self._file_metadata_unchanged(existing_page, current_metadata):
                    seen_paths.add(relative_path)
                    existing_page.last_synced_at = sync_started_at
                    # The manifest changes without the markdown changing, so the
                    # unchanged-file fast path still has to apply the labels.
                    # Skipping this is how a revoked page stays readable.
                    if access_tags is not None and list(existing_page.access_tags or []) != access_tags:
                        existing_page.access_tags = access_tags
                        relabelled += 1
                    self.knowledge_wiki_repo.save_page(existing_page)
                    skipped += 1
                    continue
                try:
                    markdown = self.markdown_wiki_service.read_markdown(company_short_name, storage_key)
                    page_payload = self._parse_markdown_page(
                        root_storage_key=wiki.root_storage_key,
                        storage_key=storage_key,
                        markdown=markdown,
                        file_metadata=current_metadata,
                    )
                    seen_paths.add(page_payload["path"])
                    unique_slug = self._resolve_unique_slug(wiki.id, page_payload["slug"], page_payload["path"])
                    page_payload["slug"] = unique_slug
                    # Same value as `relative_path` above, by construction.
                    # None leaves the column as it is: a wiki with no manifest
                    # keeps whatever labels it already had instead of being
                    # cleared by an unrelated content edit.
                    page_payload["access_tags"] = access_tags
                    self.knowledge_wiki_repo.create_or_update_page(
                        company_id=company.id,
                        wiki_id=wiki.id,
                        last_synced_at=sync_started_at,
                        **page_payload,
                    )
                    indexed += 1
                except Exception as exc:
                    failed += 1
                    errors.append({
                        "path": storage_key,
                        "error": str(exc),
                    })

            archived = self.knowledge_wiki_repo.archive_pages_not_in_paths(wiki.id, seen_paths)
            wiki.last_synced_at = sync_started_at
            self.knowledge_wiki_repo.commit()
            # Nothing is written back to the storage: the publisher owns this
            # prefix (it may replace or prune it on its next publish), and no
            # reader needs a stored index. A home written by hand is read from
            # the published index.md; a generated one is built when read.

            run.status = KnowledgeWikiSyncStatus.SUCCESS if failed == 0 else KnowledgeWikiSyncStatus.FAILED
            run.pages_seen = len(source_files)
            run.pages_indexed = indexed
            run.pages_failed = failed
            run.pages_skipped = skipped
            run.errors = errors
            run.metadata_json = {
                **(run.metadata_json or {}),
                "archived_pages": archived,
                "access_control": {
                    **access_manifest_meta,
                    "mode": access_control["mode"],
                    **self._access_manifest_coverage(access_manifest, seen_paths),
                    "pages_relabelled": relabelled,
                },
            }
            run.finished_at = datetime.now()
            self.knowledge_wiki_repo.save_sync_run(run)
            return {
                "status": "success" if failed == 0 else "partial_success",
                "wiki": self.serialize_wiki(wiki),
                "sync": self.serialize_sync_run(run),
            }
        except Exception as exc:
            run.status = KnowledgeWikiSyncStatus.FAILED
            run.errors = [{"error": str(exc)}]
            run.finished_at = datetime.now()
            self.knowledge_wiki_repo.save_sync_run(run)
            return {"status": "error", "error_message": str(exc), "sync": self.serialize_sync_run(run)}

    def get_index(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        visibility_filter: Callable[[str], bool] | None = None,
        audience_keys: list | None = None,
    ) -> dict:
        """
        The administrative view of a wiki: everything it contains (of `audience_keys`, when given).

        Access labels are deliberately not applied here. This backs the admin
        panel, which runs in an operator's context and has no end-user identity
        to match labels against — filtering it would blank the panel for a wiki
        under enforcement. The reader's index is `get_page(path="/")`, which is
        filtered. To see what a given user would get, use the visibility report.
        """
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        if not wiki:
            return {"status": "error", "error_message": "wiki not found"}
        page_entries = self._audience_entries(self._page_entries(wiki), audience_keys)
        visible_entries = self._filter_page_entries(page_entries, visibility_filter=visibility_filter)
        generated_markdown = self.markdown_wiki_service.render_generic_index(visible_entries, title=wiki.name)
        home_markdown, source_storage_key = self._resolve_home_markdown(
            company_short_name,
            wiki,
            visible_entries,
            visibility_filter=visibility_filter,
        )
        home_page = self._build_virtual_index_page(
            wiki,
            markdown=home_markdown,
            source_storage_key=source_storage_key,
            path="/",
        )
        return {
            "status": "success",
            "wiki": self.serialize_wiki(wiki),
            "entries": visible_entries,
            "markdown": home_markdown,
            "home_markdown": home_markdown,
            "home_page": home_page,
            "generated_markdown": generated_markdown,
            "generated_index_path": self.markdown_wiki_service.join_storage_path(self.GENERATED_FOLDER, self.INDEX_FILENAME),
            "generated_index_source_path": self.markdown_wiki_service.join_storage_path(self.GENERATED_FOLDER, self.INDEX_FILENAME),
            "mcp_markdown": home_markdown,
            "mcp_index_path": "/",
            "mcp_index_source_path": self._index_source_display_path(wiki, source_storage_key),
            "index_path": "/",
            "index_source_path": self._index_source_display_path(wiki, source_storage_key),
            "access_control": self._access_summary(wiki),
        }

    def _access_summary(self, wiki: KnowledgeWiki) -> dict:
        """
        The wiki's access control state, for the admin panel: the mode in force
        and how many pages carry labels. A page with none is denied to everyone
        once the mode is enforce, so that count is the number an operator has to
        look at before raising it.
        """
        access_control = self.wiki_access_control(wiki)
        pages = self.knowledge_wiki_repo.list_pages(wiki.id, include_archived=False, limit=self.MAX_PAGES)
        labelled = sum(1 for page in pages if (page.access_tags or []))
        return {
            **access_control,
            "modes": list(self.ACCESS_MODES),
            "pages": len(pages),
            "labelled": labelled,
            "unlabelled": len(pages) - labelled,
        }

    @classmethod
    def page_url(cls, company_short_name: str, wiki_key: str, path: str | None) -> str | None:
        """
        Where a person opens a page in the browser: the page viewer, at the
        page's own path, so the relative links between pages resolve without
        rewriting them. The root page is the wiki's own folder.

        `APP_BASE_URL` names the public host, because a scheduled job has no
        request to take it from; without it the request's host is used, and
        with neither there is no URL to give.
        """
        base = str(os.getenv("APP_BASE_URL") or "").strip().rstrip("/")
        if not base and has_request_context():
            base = request.url_root.rstrip("/")
        if not base:
            return None
        return "/".join((
            base,
            quote(str(company_short_name or "").strip(), safe=""),
            "wiki",
            quote(cls.normalize_wiki_key(wiki_key), safe=""),
            quote(cls._normalize_page_path(path), safe="/"),
        ))

    def _reader_url(self, company_short_name: str, wiki: KnowledgeWiki, path: str | None) -> str | None:
        # A system wiki is read through the feature that owns it; the viewer
        # answers "wiki not found" for it, so it gets no link.
        if self.is_system_wiki(wiki):
            return None
        return self.page_url(company_short_name, wiki.wiki_key, path)

    def get_page(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        path: str,
        allowed_wiki_keys: list[str] | set[str] | tuple[str, ...] | None = None,
        visibility_filter: Callable[[str], bool] | None = None,
        user_identifier: str | None = None,
        bypass_access_control: bool = False,
        include_system: bool = False,
        audience_keys: list | None = None,
    ) -> dict:
        """
        Reads one page, or the reader's home page when `path` is "/" or empty.
        With `audience_keys`, a page of another audience is "not found" and the
        home page lists only pages of those audiences (Memoria, BL-010 Fase 3).

        A system wiki answers "wiki not found" unless `include_system` is set:
        only the feature that owns it reads it this way.

        This is a reader surface, so access labels apply by default and an
        absent identity denies. `bypass_access_control` exists for the admin
        panel, which inspects a wiki as its owner and has no end-user identity to
        match labels against; it is spelled out at the call site on purpose.
        """
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        normalized_wiki_key = self.normalize_wiki_key(wiki_key)
        allowed_keys = self._normalize_allowed_wiki_keys(allowed_wiki_keys)
        if allowed_keys is not None and not allowed_keys:
            return {"status": "error", "error_message": "no published knowledge wiki resources available"}
        if allowed_keys is not None and normalized_wiki_key not in allowed_keys:
            return {"status": "error", "error_message": "wiki not exposed to MCP"}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, normalized_wiki_key)
        if not wiki or (self.is_system_wiki(wiki) and not include_system):
            return {"status": "error", "error_message": "wiki not found"}
        if not bypass_access_control:
            visibility_filter = self._access_visibility_filter(
                company_short_name,
                wiki,
                user_identifier,
                visibility_filter,
            )

        normalized_path = self._normalize_page_path(path)
        if normalized_path in {"", "/"}:
            # Pages are loaded only when the home has to be generated: one written
            # by hand is served as it is (see _resolve_home_markdown).
            markdown, source_storage_key = self._resolve_home_markdown(
                company_short_name,
                wiki,
                visibility_filter=visibility_filter,
                audience_keys=audience_keys,
            )
            return {
                "status": "success",
                "wiki": self.serialize_wiki(wiki),
                "page": {
                    **self._build_virtual_index_page(
                        wiki,
                        markdown=markdown,
                        source_storage_key=source_storage_key,
                        path="/",
                    ),
                    "url": self._reader_url(company_short_name, wiki, "/"),
                },
            }
        if normalized_path == self.INDEX_FILENAME:
            authored_index_markdown, authored_index_storage_key = self._resolve_home_markdown(
                company_short_name,
                wiki,
                visibility_filter=visibility_filter,
                audience_keys=audience_keys,
            )
            return {
                "status": "success",
                "wiki": self.serialize_wiki(wiki),
                "page": {
                    **self._build_virtual_index_page(
                        wiki,
                        markdown=authored_index_markdown,
                        source_storage_key=authored_index_storage_key,
                        path=self.INDEX_FILENAME,
                    ),
                    "url": self._reader_url(company_short_name, wiki, self.INDEX_FILENAME),
                },
            }
        page = self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_path)
        if page is None:
            page = self.knowledge_wiki_repo.get_page_by_slug(wiki.id, self.markdown_wiki_service.slugify(path))
        if page is None or page.status == KnowledgeWikiPageStatus.ARCHIVED:
            return {"status": "error", "error_message": "page not found"}
        if not self.audience_allows(page, audience_keys):
            return {"status": "error", "error_message": "page not found"}
        if visibility_filter is not None and not visibility_filter(page.path):
            # A page that exists but is withheld says so, naming the label it
            # needs. Answering "not found" would protect the content and bury the
            # mistake: an over-restricted page is never reported by anyone,
            # because nobody can tell there is anything to report.
            if isinstance(visibility_filter, AccessGate):
                return {
                    **visibility_filter.denial_payload(page.path),
                    "wiki": self.serialize_wiki(wiki),
                }
            return {"status": "error", "error_message": "page not found"}

        markdown = self.markdown_wiki_service.read_markdown(company_short_name, page.source_storage_key)
        parsed = self.markdown_wiki_service.parse_frontmatter_document(markdown)
        return {
            "status": "success",
            "wiki": self.serialize_wiki(wiki),
            "page": {
                **self.serialize_page(page, include_body=True),
                "frontmatter": parsed.get("frontmatter") or {},
                "markdown": markdown,
                "url": self._reader_url(company_short_name, wiki, page.path),
            },
        }

    def get_page_by_id(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        page_id: int,
        include_system: bool = False,
        audience_keys: list | None = None,
    ) -> dict:
        """Reads a page by its numeric id; same contract as `get_page`."""
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        if not wiki or (self.is_system_wiki(wiki) and not include_system):
            return {"status": "error", "error_message": "wiki not found"}
        page = self.knowledge_wiki_repo.get_page_by_id(wiki.id, page_id) if isinstance(page_id, int) else None
        if page is None:
            return {"status": "error", "error_message": "page not found"}
        return self.get_page(
            company_short_name,
            wiki_key=wiki.wiki_key,
            path=page.path,
            include_system=include_system,
            audience_keys=audience_keys,
        )

    def create_page(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        path: str,
        title: str | None = None,
        markdown: str | None = None,
        edited_by: str | None = None,
        change_summary: str | None = None,
        revision_metadata: dict | None = None,
    ) -> dict:
        company, wiki, error = self._resolve_managed_wiki(company_short_name, wiki_key)
        if error:
            return error
        normalized_path = self._normalize_managed_page_path(path)
        if not normalized_path:
            return {"status": "error", "error_message": "page path is required"}
        if normalized_path == self.INDEX_FILENAME:
            return {"status": "error", "error_message": "index.md is reserved for the wiki home page"}
        if self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_path):
            return {"status": "error", "error_message": "page already exists"}

        page_title = str(title or "").strip() or self._title_from_path(normalized_path)
        page_markdown = str(markdown or "").strip() or self._default_page_markdown(page_title)
        storage_key = self._page_storage_key(wiki, normalized_path)
        page = self._write_page_document(
            company_short_name,
            company_id=company.id,
            wiki=wiki,
            path=normalized_path,
            storage_key=storage_key,
            markdown=page_markdown,
        )
        self._record_page_revision(
            company_id=company.id,
            wiki=wiki,
            page=page,
            action="create",
            markdown=page_markdown,
            edited_by=edited_by,
            change_summary=change_summary,
            metadata=revision_metadata,
        )
        self._refresh_root_index_if_generated(company_short_name, wiki)
        return self.get_page(company_short_name, wiki_key=wiki.wiki_key, path=page.path, include_system=True)

    def create_pages(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        pages: dict[str, str],
        home: str | None = None,
        edited_by: str | None = None,
    ) -> dict:
        """
        Creates several pages (path -> markdown), and the home page if given,
        writing the wiki's indexes once at the end. One `create_page` per page
        rewrites them every time, which in a remote storage takes most of the time.
        Nothing is written when a path is not valid or is already taken.
        """
        company, wiki, error = self._resolve_managed_wiki(company_short_name, wiki_key)
        if error:
            return error
        normalized: dict[str, str] = {}
        for path, markdown in (pages or {}).items():
            normalized_path = self._normalize_managed_page_path(path)
            if not normalized_path or normalized_path == self.INDEX_FILENAME:
                return {"status": "error", "error_message": f"page path is not valid: {path}"}
            if normalized_path in normalized or self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_path):
                return {"status": "error", "error_message": f"page already exists: {normalized_path}"}
            normalized[normalized_path] = (
                str(markdown or "").strip() or self._default_page_markdown(self._title_from_path(normalized_path)))

        for path, markdown in normalized.items():
            page = self._write_page_document(
                company_short_name,
                company_id=company.id,
                wiki=wiki,
                path=path,
                storage_key=self._page_storage_key(wiki, path),
                markdown=markdown,
            )
            self._record_page_revision(
                company_id=company.id,
                wiki=wiki,
                page=page,
                action="create",
                markdown=markdown,
                edited_by=edited_by,
            )
        if home is not None:
            self._write_home(company_short_name, company.id, wiki, home, edited_by)
        else:
            self._refresh_root_index_if_generated(company_short_name, wiki)
        return {"status": "success", "wiki": self.serialize_wiki(wiki), "paths": list(normalized)}

    def _write_home(self, company_short_name: str, company_id: int, wiki: KnowledgeWiki, markdown: str,
                    edited_by: str | None) -> None:
        self.markdown_wiki_service.write_markdown(
            company_short_name,
            self._root_index_storage_key(wiki),
            self._mark_root_index_as_manual(markdown),
        )
        self._record_page_revision(
            company_id=company_id,
            wiki=wiki,
            page=None,
            action="update",
            path=self.INDEX_FILENAME,
            markdown=markdown,
            edited_by=edited_by,
            metadata={"root_index": True},
        )
        self._write_generated_index(company_short_name, wiki)

    def save_page(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        path: str,
        markdown: str,
        edited_by: str | None = None,
        expected_checksum: str | None = None,
        change_summary: str | None = None,
        revision_metadata: dict | None = None,
    ) -> dict:
        """
        Saves a managed page. With `expected_checksum` (the `checksum` of the
        page as the caller read it) the save is refused with
        `error_code=page_changed` when the page was saved by someone else in
        between, instead of overwriting their change.
        """
        company, wiki, error = self._resolve_managed_wiki(company_short_name, wiki_key)
        if error:
            return error
        normalized_path = self._normalize_page_path(path)
        if normalized_path in {"", "/"}:
            normalized_path = self.INDEX_FILENAME
        if not normalized_path:
            return {"status": "error", "error_message": "page path is required"}

        markdown_text = str(markdown or "")
        if normalized_path == self.INDEX_FILENAME:
            self._write_home(company_short_name, company.id, wiki, markdown_text, edited_by)
            return self.get_page(company_short_name, wiki_key=wiki.wiki_key, path=self.INDEX_FILENAME, include_system=True)

        page = self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_path)
        if page is None:
            return {"status": "error", "error_message": "page not found"}
        if expected_checksum is not None and self.page_checksum(page) != str(expected_checksum):
            return {
                "status": "error",
                "error_code": self.ERROR_PAGE_CHANGED,
                "error_message": "page changed since it was read",
            }
        # The wiki's indexes list each page's path, title and summary: when an
        # edit changes neither (most of the compiler's do not), they stay as they
        # are instead of being rewritten from every page (Fase 1, R7).
        listed_before = self._index_entry_key(page)
        page = self._write_page_document(
            company_short_name,
            company_id=company.id,
            wiki=wiki,
            path=normalized_path,
            storage_key=page.source_storage_key,
            markdown=markdown_text,
        )
        self._record_page_revision(
            company_id=company.id,
            wiki=wiki,
            page=page,
            action="update",
            markdown=markdown_text,
            edited_by=edited_by,
            change_summary=change_summary,
            metadata=revision_metadata,
        )
        if self._index_entry_key(page) != listed_before:
            self._refresh_root_index_if_generated(company_short_name, wiki)
        return self.get_page(company_short_name, wiki_key=wiki.wiki_key, path=normalized_path, include_system=True)

    def delete_page(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        path: str,
        edited_by: str | None = None,
    ) -> dict:
        company, wiki, error = self._resolve_managed_wiki(company_short_name, wiki_key)
        if error:
            return error
        normalized_path = self._normalize_page_path(path)
        if normalized_path in {"", "/", self.INDEX_FILENAME}:
            return {"status": "error", "error_message": "index.md cannot be deleted"}
        page = self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_path)
        if page is None:
            return {"status": "error", "error_message": "page not found"}
        markdown = self.markdown_wiki_service.read_markdown(company_short_name, page.source_storage_key)
        self._record_page_revision(
            company_id=company.id,
            wiki=wiki,
            page=page,
            action="delete",
            markdown=markdown,
            edited_by=edited_by,
        )
        self.markdown_wiki_service.delete_markdown(company_short_name, page.source_storage_key)
        self.knowledge_wiki_repo.delete_page(wiki.id, normalized_path)
        self._refresh_root_index_if_generated(company_short_name, wiki)
        return {"status": "success", "wiki_key": wiki.wiki_key, "path": normalized_path}

    def move_page(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        path: str,
        new_path: str,
        title: str | None = None,
        edited_by: str | None = None,
    ) -> dict:
        company, wiki, error = self._resolve_managed_wiki(company_short_name, wiki_key)
        if error:
            return error

        normalized_path = self._normalize_page_path(path)
        if normalized_path in {"", "/", self.INDEX_FILENAME}:
            return {"status": "error", "error_message": "index.md cannot be moved"}

        normalized_new_path = self._normalize_managed_page_path(new_path)
        if not normalized_new_path:
            return {"status": "error", "error_message": "new page path is required"}
        if normalized_new_path == self.INDEX_FILENAME:
            return {"status": "error", "error_message": "index.md is reserved for the wiki home page"}

        page = self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_path)
        if page is None:
            return {"status": "error", "error_message": "page not found"}

        existing_target = self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_new_path)
        if existing_target is not None and existing_target.id != page.id:
            return {"status": "error", "error_message": "target page already exists"}

        old_storage_key = page.source_storage_key
        new_storage_key = self._page_storage_key(wiki, normalized_new_path)
        original_markdown = self.markdown_wiki_service.read_markdown(company_short_name, old_storage_key)
        moved_markdown = self._apply_title_to_markdown(original_markdown, title)

        self.markdown_wiki_service.write_markdown(company_short_name, new_storage_key, moved_markdown)
        if new_storage_key != old_storage_key:
            self.markdown_wiki_service.delete_markdown(company_short_name, old_storage_key)

        page_payload = self._parse_markdown_page(
            root_storage_key=wiki.root_storage_key,
            storage_key=new_storage_key,
            markdown=moved_markdown,
            file_metadata={},
        )
        page.path = normalized_new_path
        page.slug = self._resolve_unique_slug(wiki.id, page_payload["slug"], normalized_new_path)
        page.title = page_payload["title"]
        page.summary = page_payload["summary"]
        page.body_text = page_payload["body_text"]
        page.source_storage_key = new_storage_key
        page.status = page_payload["status"]
        page.tags = page_payload["tags"]
        page.owner = page_payload["owner"]
        page.source_meta = self.markdown_wiki_service.make_json_safe(
            {
                **(page_payload.get("source_meta") or {}),
                "origin": "managed",
                "moved_from": normalized_path,
            }
        )
        page = self.knowledge_wiki_repo.save_page(page)

        self._record_page_revision(
            company_id=company.id,
            wiki=wiki,
            page=page,
            action="move",
            path=normalized_new_path,
            previous_path=normalized_path,
            markdown=moved_markdown,
            edited_by=edited_by,
            metadata={
                "old_storage_key": old_storage_key,
                "new_storage_key": new_storage_key,
            },
        )
        self._refresh_root_index_if_generated(company_short_name, wiki)
        return self.get_page(company_short_name, wiki_key=wiki.wiki_key, path=normalized_new_path, include_system=True)

    def list_page_revisions(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        path: str | None = None,
        limit: int = 50,
    ) -> dict:
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found", "revisions": []}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        if not wiki:
            return {"status": "error", "error_message": "wiki not found", "revisions": []}

        normalized_path = self._normalize_page_path(path or "")
        if normalized_path in {"", "/"}:
            normalized_path = self.INDEX_FILENAME
        page = self.knowledge_wiki_repo.get_page_by_path(wiki.id, normalized_path) if normalized_path else None
        revisions = self.knowledge_wiki_repo.list_page_revisions(
            wiki.id,
            path=normalized_path or None,
            page_id=page.id if page else None,
            limit=limit,
        )
        return {
            "status": "success",
            "wiki": self.serialize_wiki(wiki),
            "path": normalized_path or None,
            "revisions": [self.serialize_page_revision(revision) for revision in revisions],
        }

    def search_pages(
        self,
        company_short_name: str,
        *,
        query: str,
        wiki_key: str | None = None,
        limit: int = 5,
        allowed_wiki_keys: list[str] | set[str] | tuple[str, ...] | None = None,
        visibility_filter: Callable[[str], bool] | None = None,
        user_identifier: str | None = None,
        include_system: bool = False,
        audience_keys: list | None = None,
    ) -> dict:
        """
        Without `wiki_key`, searches every tenant wiki except system wikis. A
        system wiki is searched only when named and `include_system` is set.
        `audience_keys` (Memoria, BL-010 Fase 3): only pages of those audiences
        (None in the list is the whole company); omitted, no audience filter.
        """
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "results": [], "error_message": "company not found"}
        normalized_query = self._normalize_text(query)
        query_tokens = self._tokenize(query)
        allowed_keys = self._normalize_allowed_wiki_keys(allowed_wiki_keys)
        normalized_wiki_key = self.normalize_wiki_key(wiki_key) if wiki_key else None
        if allowed_keys is not None and not allowed_keys:
            return {
                "status": "error",
                "query": query,
                "wiki_key": normalized_wiki_key,
                "count": 0,
                "results": [],
                "error_message": "no published knowledge wiki resources available",
            }
        if wiki_key:
            if allowed_keys is not None and normalized_wiki_key not in allowed_keys:
                return {
                    "status": "error",
                    "query": query,
                    "wiki_key": normalized_wiki_key,
                    "count": 0,
                    "results": [],
                    "error_message": "wiki not exposed to MCP",
                }
            wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, normalized_wiki_key)
            wikis = [wiki] if wiki and (include_system or not self.is_system_wiki(wiki)) else []
        else:
            wikis = [
                wiki for wiki in self.knowledge_wiki_repo.list_wikis(company.id, include_archived=False)
                if not self.is_system_wiki(wiki)
            ]
            if allowed_keys is not None:
                wikis = [
                    wiki for wiki in wikis
                    if wiki and self.normalize_wiki_key(wiki.wiki_key) in allowed_keys
                ]

        try:
            indexed = self._indexed_search(
                company_short_name, wikis, query, normalized_query, limit, user_identifier, visibility_filter,
                audience_keys=audience_keys)
        except WikiSearchTimeout:
            return {
                "status": "error",
                "query": query,
                "wiki_key": normalized_wiki_key,
                "count": 0,
                "results": [],
                "error_message": "the wiki search is busy; try again in a moment",
            }
        if indexed is not None:
            return {
                "status": "success",
                "query": query,
                "wiki_key": normalized_wiki_key,
                "count": len(indexed),
                "results": indexed,
            }

        results = []
        for wiki in wikis:
            if not wiki or wiki.status == KnowledgeWikiStatus.ARCHIVED:
                continue
            # Per wiki: each one carries its own access control mode.
            wiki_filter = self._access_visibility_filter(
                company_short_name,
                wiki,
                user_identifier,
                visibility_filter,
            )
            pages = self.knowledge_wiki_repo.list_pages(wiki.id, include_archived=False, limit=self.MAX_PAGES)
            for page in pages:
                if page.status == KnowledgeWikiPageStatus.ARCHIVED:
                    continue
                if not self.audience_allows(page, audience_keys):
                    continue
                # Filtered before scoring: a denied page must not even influence
                # the ranking, let alone contribute a snippet.
                if wiki_filter is not None and not wiki_filter(page.path):
                    continue
                score = self._score_page_match(normalized_query, query_tokens, page)
                if normalized_query and score <= 0:
                    continue
                results.append({
                    **self.serialize_page(page, include_body=False),
                    "wiki_key": wiki.wiki_key,
                    "wiki_name": wiki.name,
                    "url": self._reader_url(company_short_name, wiki, page.path),
                    "score": round(score if score > 0 else 1.0, 4),
                })

        results.sort(
            key=lambda item: (
                float(item.get("score") or 0),
                item.get("updated_at") or "",
                item.get("path") or "",
            ),
            reverse=True,
        )
        bounded_limit = min(max(int(limit or 5), 1), 25)
        return {
            "status": "success",
            "query": query,
            "wiki_key": normalized_wiki_key,
            "count": len(results[:bounded_limit]),
            "results": results[:bounded_limit],
        }

    # The index search asks for more candidates than it returns: pages the reader
    # may not see are dropped after ranking.
    INDEX_CANDIDATES = 60

    def _indexed_search(self, company_short_name: str, wikis: list, query: str, normalized_query: str, limit,
                        user_identifier, visibility_filter, audience_keys: list | None = None) -> list[dict] | None:
        """
        The search on the page index (iat_knowledge_wiki_page_index): one hybrid
        query, words and meaning fused by RRF, as the RAG. None when it does not
        apply (no query, not Postgres) or fails, and the full scan answers.
        """
        if not normalized_query or not self.knowledge_wiki_repo.is_postgres():
            return None
        live = [wiki for wiki in wikis if wiki and wiki.status != KnowledgeWikiStatus.ARCHIVED]
        if not live:
            return []
        try:
            embedding = self.page_index_service.query_embedding(company_short_name, query)
            ranked = self.knowledge_wiki_repo.hybrid_search_pages(
                [wiki.id for wiki in live], query, embedding, candidates=self.INDEX_CANDIDATES,
                audience_keys=audience_keys)
        except WikiSearchTimeout:
            # Not the scan: when the database is that slow, reading every page
            # into Python only makes it slower for everyone.
            self.knowledge_wiki_repo.rollback()
            logging.warning("Wiki search timed out for %s", company_short_name)
            raise
        except Exception as exc:
            self.knowledge_wiki_repo.rollback()
            logging.warning("Indexed wiki search failed for %s, scanning instead: %s", company_short_name, exc)
            return None
        by_id = {wiki.id: wiki for wiki in live}
        filters: dict[int, object] = {}
        bounded_limit = min(max(int(limit or 5), 1), 25)
        pages = self.knowledge_wiki_repo.get_pages_by_ids(list(by_id), [page_id for page_id, _ in ranked])
        results = []
        for page_id, score in ranked:
            page = pages.get(page_id)
            if page is None or page.status == KnowledgeWikiPageStatus.ARCHIVED:
                continue
            if not self.audience_allows(page, audience_keys):
                continue
            wiki = by_id.get(page.wiki_id)
            if wiki.id not in filters:
                # Per wiki: each one carries its own access control mode.
                filters[wiki.id] = self._access_visibility_filter(
                    company_short_name, wiki, user_identifier, visibility_filter)
            wiki_filter = filters[wiki.id]
            if wiki_filter is not None and not wiki_filter(page.path):
                continue
            results.append({
                **self.serialize_page(page, include_body=False),
                "wiki_key": wiki.wiki_key,
                "wiki_name": wiki.name,
                "url": self._reader_url(company_short_name, wiki, page.path),
                "score": round(score, 6),
            })
            if len(results) >= bounded_limit:
                break
        return results

    @property
    def page_index_service(self):
        # Resolved here, not injected: the embedding service builds on the company configuration.
        from iatoolkit import current_iatoolkit
        from iatoolkit.services.wiki_page_index_service import WikiPageIndexService
        return current_iatoolkit().get_injector().get(WikiPageIndexService)

    def lint_wikis(self, company_short_name: str, *, wiki_key: str | None = None) -> dict:
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        if wiki_key:
            wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
            wikis = [wiki] if wiki else []
        else:
            wikis = self.knowledge_wiki_repo.list_wikis(company.id, include_archived=False)

        issues = []
        checked_pages = 0
        for wiki in wikis:
            if not wiki or wiki.status == KnowledgeWikiStatus.ARCHIVED:
                continue
            pages = self.knowledge_wiki_repo.list_pages(wiki.id, include_archived=False, limit=self.MAX_PAGES)
            checked_pages += len(pages)
            issues.extend(self._lint_wiki_pages(wiki, pages))

        return {
            "status": "success",
            "checked_wikis": len([wiki for wiki in wikis if wiki]),
            "checked_pages": checked_pages,
            "issues": issues,
            "issue_count": len(issues),
        }

    def _access_visibility_filter(
        self,
        company_short_name: str,
        wiki: KnowledgeWiki,
        user_identifier: str | None,
        base_filter: Callable[[str], bool] | None,
    ) -> Callable[[str], bool] | None:
        """
        Composes the caller's filter with this wiki's label-based one.

        With access control off the caller's filter is returned untouched, so a
        wiki that never opted in behaves exactly as it did before. In dry_run the
        decision is computed and logged but not applied, which is how a corpus of
        this size gets switched on without a blackout. In enforce it is applied.

        Returns a gate that is callable like any other filter, and that can also
        explain a single denial — see `AccessGate.denial_payload`.
        """
        access_control = self.wiki_access_control(wiki)
        mode = access_control["mode"]
        if mode == self.ACCESS_MODE_OFF:
            return base_filter

        return AccessGate(
            service=self,
            company_short_name=company_short_name,
            wiki=wiki,
            user_identifier=user_identifier,
            base_filter=base_filter,
            mode=mode,
            user_labels=self._resolve_access_labels(company_short_name, user_identifier),
        )

    def _resolve_access_labels(self, company_short_name: str, user_identifier: str | None):
        if not str(user_identifier or "").strip():
            # Denied here rather than by asking the resolver what an anonymous
            # reader holds: with no identity there is nothing to match labels
            # against, and this must not depend on a resolver being careful.
            logging.info(
                "Wiki access control is on for %s and the request carries no identity; denying.",
                company_short_name,
            )
            return None

        resolver = type(self)._access_label_resolver
        if not callable(resolver):
            logging.warning(
                "Wiki access control is on for %s but no label resolver is registered; denying.",
                company_short_name,
            )
            return None
        try:
            return resolver(company_short_name, user_identifier)
        except Exception as exc:
            logging.warning(
                "Could not resolve wiki access labels for %s/%s: %s",
                company_short_name,
                user_identifier,
                exc,
            )
            return None

    def set_access_control_mode(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        mode: str,
        allow_dark: bool = False,
    ) -> dict:
        """
        Raises or lowers a wiki's access control mode, and nothing else.

        Deliberately not routed through `configure_wiki`: that one rebuilds the
        wiki from its arguments, so calling it with only settings would rename the
        wiki and repoint its storage prefix to the default. This touches
        `settings.access_control` and leaves every other field alone.

        Enforcing a wiki whose pages carry no labels at all would serve nothing
        to anyone, which is never the intent, so that case is refused unless
        `allow_dark` says otherwise.
        """
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        if not wiki:
            return {"status": "error", "error_message": "wiki not found"}

        requested_mode = str(mode or "").strip().lower()
        if requested_mode not in self.ACCESS_MODES:
            # Not normalized silently: an unrecognized mode here would read as
            # 'off' and quietly turn access control off.
            return {
                "status": "error",
                "error_message": f"mode must be one of {', '.join(self.ACCESS_MODES)}",
            }

        pages = self.knowledge_wiki_repo.list_pages(wiki.id, include_archived=False, limit=self.MAX_PAGES)
        labelled = sum(1 for page in pages if (page.access_tags or []))
        previous = self.wiki_access_control(wiki)
        if requested_mode == self.ACCESS_MODE_ENFORCE and not labelled and not allow_dark:
            return {
                "status": "error",
                "error_message": (
                    f"wiki '{wiki.wiki_key}' has no page carrying access labels, so enforcing would "
                    "hide all of it from everyone. Sync the access manifest first."
                ),
            }

        settings = dict(wiki.settings if isinstance(wiki.settings, dict) else {})
        # Reassigned rather than mutated in place: an in-place change to a JSON
        # column is not tracked and would never be written.
        settings["access_control"] = {
            "mode": requested_mode,
            "manifest": previous["manifest"],
        }
        wiki.settings = settings
        self.knowledge_wiki_repo.commit()

        return {
            "status": "success",
            "wiki_key": wiki.wiki_key,
            "previous_mode": previous["mode"],
            "mode": requested_mode,
            "manifest": previous["manifest"],
            "manifest_status": self._probe_access_manifest(company_short_name, wiki, requested_mode),
            "pages": len(pages),
            "labelled": labelled,
            "unlabelled": len(pages) - labelled,
        }

    def _probe_access_manifest(self, company_short_name: str, wiki: KnowledgeWiki, mode: str) -> str:
        """
        Reports whether the manifest could be read right now, without failing.

        Answers the question that matters after raising the mode: would the next
        sync abort? From dry_run up the manifest is required.
        """
        try:
            _pages, meta = self._load_access_manifest(
                company_short_name,
                wiki,
                {"mode": self.ACCESS_MODE_OFF, "manifest": self.wiki_access_control(wiki)["manifest"]},
            )
        except Exception as exc:
            return f"error: {exc}"
        status = str(meta.get("manifest_status") or "unknown")
        if status != "loaded" and mode != self.ACCESS_MODE_OFF:
            return f"{status} (the next sync will abort while the mode is '{mode}')"
        return status

    def access_visibility_report(
        self,
        company_short_name: str,
        *,
        wiki_key: str,
        user_labels: Any,
    ) -> dict:
        """
        What a reader holding `user_labels` would see of a wiki, without reading
        a single page. Diagnostics: this is how an operator checks a real user
        against the synced manifest before anyone turns enforcement on.
        """
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        if not wiki:
            return {"status": "error", "error_message": "wiki not found"}

        pages = self.knowledge_wiki_repo.list_pages(wiki.id, include_archived=False, limit=self.MAX_PAGES)
        visible: list[str] = []
        denied: list[str] = []
        unlabelled: list[str] = []
        for page in pages:
            if not (page.access_tags or []):
                unlabelled.append(page.path)
            if self.page_is_visible(page.access_tags, user_labels):
                visible.append(page.path)
            else:
                denied.append(page.path)

        access_control = self.wiki_access_control(wiki)
        return {
            "status": "success",
            "wiki_key": wiki.wiki_key,
            "mode": access_control["mode"],
            "pages": len(pages),
            "visible": len(visible),
            "denied": len(denied),
            "unlabelled": len(unlabelled),
            "visible_sample": visible[:20],
            "denied_sample": denied[:20],
        }

    def _get_or_create_wiki(
        self,
        company: Company,
        *,
        company_short_name: str,
        wiki_key: str,
        root_storage_key: str | None = None,
        name: str | None = None,
        description: str | None = None,
    ) -> KnowledgeWiki | None:
        normalized_key = self.normalize_wiki_key(wiki_key)
        if not normalized_key:
            return None
        existing = self.knowledge_wiki_repo.get_wiki_by_key(company.id, normalized_key)
        if existing:
            if root_storage_key or name or description is not None:
                return self.knowledge_wiki_repo.create_or_update_wiki(
                    company_id=company.id,
                    wiki_key=normalized_key,
                    name=str(name or existing.name or normalized_key).strip(),
                    description=description if description is not None else existing.description,
                    root_storage_key=self._normalize_root_storage_key(root_storage_key or existing.root_storage_key),
                    status=existing.status,
                    settings=self._normalize_wiki_settings(
                        existing.settings,
                        existing_settings=existing.settings,
                        default_authoring_mode=self.AUTHORING_MODE_EXTERNAL_SYNC,
                    ),
                )
            return existing
        return self.knowledge_wiki_repo.create_or_update_wiki(
            company_id=company.id,
            wiki_key=normalized_key,
            name=str(name or normalized_key).strip(),
            description=str(description or "").strip() or None,
            root_storage_key=self._normalize_root_storage_key(
                root_storage_key or self.default_root_storage_key(company_short_name, normalized_key)
            ),
            status=KnowledgeWikiStatus.PUBLISHED,
            settings=self._normalize_wiki_settings(
                {},
                existing_settings=None,
                default_authoring_mode=self.AUTHORING_MODE_EXTERNAL_SYNC,
            ),
        )

    def _resolve_managed_wiki(
        self,
        company_short_name: str,
        wiki_key: str,
    ) -> tuple[Company | None, KnowledgeWiki | None, dict | None]:
        company = self._get_company(company_short_name)
        if not company:
            return None, None, {"status": "error", "error_message": "company not found"}
        normalized_key = self.normalize_wiki_key(wiki_key)
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, normalized_key)
        if not wiki:
            return company, None, {"status": "error", "error_message": "wiki not found"}
        if self.wiki_authoring_mode(wiki) != self.AUTHORING_MODE_MANAGED:
            return company, wiki, {
                "status": "error",
                "error_message": "wiki is read-only because its source of truth is external storage",
            }
        return company, wiki, None

    def _normalize_wiki_settings(
        self,
        settings: dict | None,
        *,
        existing_settings: dict | None = None,
        default_authoring_mode: str | None = None,
    ) -> dict:
        normalized = dict(existing_settings or {})
        if isinstance(settings, dict):
            normalized.update(settings)
        normalized["authoring_mode"] = self.normalize_authoring_mode(
            normalized.get("authoring_mode") or default_authoring_mode
        )
        return normalized

    def _load_access_manifest(
        self,
        company_short_name: str,
        wiki: KnowledgeWiki,
        access_control: dict,
    ) -> tuple[dict[str, list[str]] | None, dict]:
        """
        Loads the wiki's access manifest: relative page path -> visibility labels.

        Returns `(None, meta)` when there is no usable manifest and the wiki does
        not require one, so a wiki with access control off syncs exactly as it
        does today. When the mode is dry_run or enforce, an unusable manifest
        raises instead: indexing the corpus as unlabelled would deny every page,
        and doing that quietly is worse than a failed run someone can read.
        """
        manifest_path = str(access_control.get("manifest") or self.ACCESS_MANIFEST_FILENAME).strip()
        storage_key = self.markdown_wiki_service.join_storage_path(wiki.root_storage_key, manifest_path)
        required = access_control.get("mode") != self.ACCESS_MODE_OFF
        meta: dict = {"manifest_path": manifest_path, "manifest_status": "absent"}

        try:
            raw = self.storage_service.get_document_content(company_short_name, storage_key)
        except Exception as exc:
            if required:
                raise ValueError(
                    self._access_manifest_error(wiki, access_control, manifest_path, f"could not be read: {exc}")
                ) from exc
            logging.info(
                "Wiki '%s' has no access manifest at %s; access labels left untouched.",
                wiki.wiki_key,
                storage_key,
            )
            return None, meta

        try:
            pages, document_meta = self._parse_access_manifest(raw)
        except ValueError as exc:
            meta["manifest_status"] = "invalid"
            meta["manifest_error"] = str(exc)
            if required:
                raise ValueError(
                    self._access_manifest_error(wiki, access_control, manifest_path, str(exc))
                ) from exc
            logging.warning(
                "Wiki '%s' has an unusable access manifest at %s: it %s. Access labels left untouched.",
                wiki.wiki_key,
                storage_key,
                exc,
            )
            return None, meta

        meta.update({
            "manifest_status": "loaded",
            "manifest_checksum": hashlib.sha256(bytes(raw)).hexdigest(),
            "manifest_entries": len(pages),
            **document_meta,
        })
        return pages, meta

    @classmethod
    def _parse_access_manifest(cls, raw: bytes) -> tuple[dict[str, list[str]], dict]:
        try:
            document = json.loads(bytes(raw or b"").decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ValueError(f"is not valid JSON ({exc})") from exc
        if not isinstance(document, dict):
            raise ValueError("is not a JSON object")
        raw_pages = document.get("pages")
        if not isinstance(raw_pages, dict):
            raise ValueError("has no 'pages' object mapping relative path to labels")

        pages: dict[str, list[str]] = {}
        for raw_path, raw_labels in raw_pages.items():
            path = cls._normalize_manifest_path(raw_path)
            if not path:
                continue
            if isinstance(raw_labels, dict):
                raw_labels = raw_labels.get("tags", raw_labels.get("labels"))
            labels = cls._normalize_access_tags(raw_labels)
            previous = pages.get(path)
            if previous is not None and previous != labels:
                # Two keys naming the same page with different labels: which one
                # wins would be arbitrary, and arbitrary is not an answer to a
                # question about who may read the page.
                raise ValueError(f"maps '{path}' more than once with different labels")
            pages[path] = labels
        if not pages:
            raise ValueError("declares no pages")

        document_meta = {}
        for key in ("version", "generated_at"):
            value = str(document.get(key) or "").strip()
            if value:
                document_meta[f"manifest_{key}"] = value
        return pages, document_meta

    @classmethod
    def _access_manifest_error(
        cls,
        wiki: KnowledgeWiki,
        access_control: dict,
        manifest_path: str,
        reason: str,
    ) -> str:
        return (
            f"access manifest '{manifest_path}' is required for wiki '{wiki.wiki_key}' "
            f"(access_control.mode='{access_control.get('mode')}') but it {reason}. "
            "No page was modified, so the previously synced corpus stays served."
        )

    @staticmethod
    def _manifest_access_tags(manifest: dict[str, list[str]] | None, path: str) -> list[str] | None:
        """
        Labels for one page. `None` means there is no manifest, so callers leave
        the stored labels alone; `[]` means the manifest has no entry for this
        page, which denies it — 'public' is an explicit label, not an absence.
        """
        if manifest is None:
            return None
        return list(manifest.get(path) or [])

    @staticmethod
    def _access_manifest_coverage(
        manifest: dict[str, list[str]] | None,
        seen_paths: set[str],
    ) -> dict:
        if manifest is None:
            return {}
        missing = sorted(path for path in seen_paths if path not in manifest)
        orphans = sorted(path for path in manifest if path not in seen_paths)
        return {
            "pages_without_manifest_entry": len(missing),
            "pages_without_manifest_entry_sample": missing[:20],
            "manifest_entries_without_page": len(orphans),
            "manifest_entries_without_page_sample": orphans[:20],
        }

    @classmethod
    def _normalize_manifest_path(cls, value: str) -> str:
        return cls._normalize_page_path(cls._collapse_relative_page_path(value))

    @staticmethod
    def _normalize_access_tags(value: Any) -> list[str]:
        """
        Visibility labels: lowercased for case-insensitive comparison against the
        labels a user holds, deduplicated, and sorted so that reordering the
        manifest is not read as a change.

        Unlike `_normalize_tags` there is no cap: silently dropping the 26th
        label would silently narrow who can read the page.
        """
        if isinstance(value, str):
            raw_labels = re.split(r"[,\s]+", value)
        elif isinstance(value, (list, tuple, set)):
            raw_labels = list(value)
        else:
            raw_labels = []
        labels: list[str] = []
        for label in raw_labels:
            normalized = str(label or "").strip().lower()
            if normalized and normalized not in labels:
                labels.append(normalized)
        return sorted(labels)

    def _page_entries(self, wiki: KnowledgeWiki) -> list[dict]:
        # Entries are serialized without the body, so it is not loaded either.
        pages = self.knowledge_wiki_repo.list_pages(
            wiki.id,
            include_archived=False,
            limit=self.MAX_PAGES,
            include_body=False,
        )
        return [self.serialize_page(page, include_body=False) for page in pages]

    def _root_index_storage_key(self, wiki: KnowledgeWiki) -> str:
        return self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.INDEX_FILENAME,
        )

    def _page_storage_key(self, wiki: KnowledgeWiki, path: str) -> str:
        return self.markdown_wiki_service.join_storage_path(wiki.root_storage_key, path)

    def _render_root_index_markdown(self, wiki: KnowledgeWiki, entries: list[dict]) -> str:
        frontmatter = {
            "title": wiki.name,
            "summary": str(wiki.description or "").strip(),
            "status": "published",
            self.ROOT_INDEX_GENERATED_FLAG: True,
        }
        body_lines = [f"# {wiki.name}", ""]
        if str(wiki.description or "").strip():
            body_lines.append(str(wiki.description or "").strip())
            body_lines.append("")
        body_lines.append("## Available pages")
        body_lines.append("")
        body_lines.extend(self.markdown_wiki_service._render_index_entry_lines(entries))
        return self.markdown_wiki_service.render_frontmatter_document(frontmatter, "\n".join(body_lines).strip())

    def _ensure_root_index(
        self,
        company_short_name: str,
        wiki: KnowledgeWiki,
        *,
        entries: list[dict],
        force: bool = False,
    ) -> tuple[str, str]:
        storage_key = self._root_index_storage_key(wiki)
        existing = self.markdown_wiki_service.read_optional_markdown(company_short_name, storage_key)
        if existing and not force:
            return existing, storage_key
        markdown = self._render_root_index_markdown(wiki, entries)
        self.markdown_wiki_service.write_markdown(company_short_name, storage_key, markdown)
        return markdown, storage_key

    def _resolve_home_markdown(
        self,
        company_short_name: str,
        wiki: KnowledgeWiki,
        entries: list[dict] | None = None,
        visibility_filter: Callable[[str], bool] | None = None,
        audience_keys: list | None = None,
    ) -> tuple[str, str]:
        """
        The home page: the root index.md written by hand, or a generated list.

        A home written by hand is the same page for every reader, with or without
        access control: it is not a page of the wiki, carries no labels, and what
        it links to is its authors' decision. A linked page the reader may not
        open answers "forbidden" when opened, as any other link does. It is read
        from storage and returned as it is, without loading the wiki's pages, so
        a large wiki costs one file read per home read.

        Only the generated list is built per reader, from the pages that reader
        may see, because it carries the title and summary of every page it lists
        and a withheld page must not leak them. `entries` (already narrowed by
        the caller) or `audience_keys` narrow it further.
        """
        storage_key = self._root_index_storage_key(wiki)
        markdown = self.markdown_wiki_service.read_optional_markdown(company_short_name, storage_key)
        if markdown and not self._root_index_is_generated(markdown):
            return markdown, storage_key

        all_entries = self._page_entries(wiki)
        if entries is None:
            entries = self._audience_entries(all_entries, audience_keys)
        # An empty list is "nothing visible" (an audience with no pages), never "everything".
        visible_entries = self._filter_page_entries(entries, visibility_filter=visibility_filter)
        if visibility_filter is not None and len(visible_entries) != len(all_entries):
            generated_storage_key = self.markdown_wiki_service.join_storage_path(
                wiki.root_storage_key,
                self.GENERATED_FOLDER,
                self.INDEX_FILENAME,
            )
            return self._render_root_index_markdown(wiki, visible_entries), generated_storage_key
        if markdown:
            # Generated from the pages: rendered from the pages there are now, so a
            # stored copy that fell behind never lists pages that are gone.
            return self._render_root_index_markdown(wiki, visible_entries), storage_key
        generated_storage_key = self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.GENERATED_FOLDER,
            self.INDEX_FILENAME,
        )
        return self._render_root_index_markdown(wiki, visible_entries), generated_storage_key

    @staticmethod
    def _filter_page_entries(
        entries: list[dict],
        *,
        visibility_filter: Callable[[str], bool] | None,
    ) -> list[dict]:
        if visibility_filter is None:
            return list(entries or [])
        filtered: list[dict] = []
        for entry in entries or []:
            path = str((entry or {}).get("path") or "").strip()
            if not path or visibility_filter(path):
                filtered.append(entry)
        return filtered

    def _root_index_is_generated(self, markdown: str | None) -> bool:
        parsed = self.markdown_wiki_service.parse_frontmatter_document(markdown or "")
        frontmatter = parsed.get("frontmatter") if isinstance(parsed.get("frontmatter"), dict) else {}
        return bool(frontmatter.get(self.ROOT_INDEX_GENERATED_FLAG))

    @staticmethod
    def _index_entry_key(page: KnowledgeWikiPage) -> tuple:
        """What a page contributes to the wiki's indexes."""
        status = page.status.value if hasattr(page.status, "value") else str(page.status)
        return (page.path, page.title, page.summary or "", status, tuple(page.tags or []))

    def _refresh_root_index_if_generated(self, company_short_name: str, wiki: KnowledgeWiki) -> None:
        storage_key = self._root_index_storage_key(wiki)
        existing = self.markdown_wiki_service.read_optional_markdown(company_short_name, storage_key)
        if not existing or self._root_index_is_generated(existing):
            self._ensure_root_index(
                company_short_name,
                wiki,
                entries=self._page_entries(wiki),
                force=True,
            )
        self._write_generated_index(company_short_name, wiki)

    def _mark_root_index_as_manual(self, markdown: str) -> str:
        parsed = self.markdown_wiki_service.parse_frontmatter_document(markdown)
        frontmatter = parsed.get("frontmatter") if isinstance(parsed.get("frontmatter"), dict) else {}
        body = str(parsed.get("body") or "").strip()
        if not frontmatter and not str(markdown or "").lstrip().startswith("---"):
            return str(markdown or "")
        frontmatter[self.ROOT_INDEX_GENERATED_FLAG] = False
        return self.markdown_wiki_service.render_frontmatter_document(frontmatter, body)

    def _write_page_document(
        self,
        company_short_name: str,
        *,
        company_id: int,
        wiki: KnowledgeWiki,
        path: str,
        storage_key: str,
        markdown: str,
    ) -> KnowledgeWikiPage:
        self.markdown_wiki_service.write_markdown(company_short_name, storage_key, markdown)
        page_payload = self._parse_markdown_page(
            root_storage_key=wiki.root_storage_key,
            storage_key=storage_key,
            markdown=markdown,
            file_metadata={},
        )
        page_payload["path"] = path
        page_payload["slug"] = self._resolve_unique_slug(wiki.id, page_payload["slug"], path)
        page_payload["source_meta"] = self.markdown_wiki_service.make_json_safe(
            {
                **(page_payload.get("source_meta") or {}),
                "origin": "managed",
            }
        )
        return self.knowledge_wiki_repo.create_or_update_page(
            company_id=company_id,
            wiki_id=wiki.id,
            last_synced_at=wiki.last_synced_at,
            **page_payload,
        )

    def _apply_title_to_markdown(self, markdown: str, title: str | None) -> str:
        normalized_title = str(title or "").strip()
        if not normalized_title:
            return str(markdown or "")
        parsed = self.markdown_wiki_service.parse_frontmatter_document(markdown)
        frontmatter = parsed.get("frontmatter") if isinstance(parsed.get("frontmatter"), dict) else {}
        frontmatter["title"] = normalized_title
        return self.markdown_wiki_service.render_frontmatter_document(
            frontmatter,
            str(parsed.get("body") or "").strip(),
        )

    def _record_page_revision(
        self,
        *,
        company_id: int,
        wiki: KnowledgeWiki,
        page: KnowledgeWikiPage | None,
        action: str,
        markdown: str | None,
        edited_by: str | None = None,
        path: str | None = None,
        previous_path: str | None = None,
        title: str | None = None,
        change_summary: str | None = None,
        metadata: dict | None = None,
    ) -> None:
        markdown_text = str(markdown or "")
        parsed = self.markdown_wiki_service.parse_frontmatter_document(markdown_text)
        frontmatter = parsed.get("frontmatter") if isinstance(parsed.get("frontmatter"), dict) else {}
        body = str(parsed.get("body") or "").strip()
        raw_path = path or (page.path if page else "")
        revision_path = self._normalize_page_path(raw_path)
        if revision_path in {"", "/"}:
            revision_path = self.INDEX_FILENAME
        revision_title = str(title or page.title if page else title or "").strip()
        if not revision_title:
            revision_title = self._page_title(revision_path, body, frontmatter)
        checksum = hashlib.sha256(markdown_text.encode("utf-8")).hexdigest() if markdown_text else None
        self.knowledge_wiki_repo.create_page_revision(
            company_id=company_id,
            wiki_id=wiki.id,
            page_id=page.id if page else None,
            action=str(action or "update").strip().lower() or "update",
            path=revision_path,
            previous_path=self._normalize_page_path(previous_path or "") or None,
            title=revision_title,
            markdown=markdown_text,
            checksum=checksum,
            edited_by=str(edited_by or "").strip() or None,
            change_summary=str(change_summary or "").strip() or None,
            metadata_json=self.markdown_wiki_service.make_json_safe(metadata or {}),
        )

    def _default_page_markdown(self, title: str) -> str:
        frontmatter = {
            "title": title,
            "summary": "",
            "status": "published",
            "tags": [],
        }
        body = f"# {title}\n\n"
        return self.markdown_wiki_service.render_frontmatter_document(frontmatter, body)

    def _title_from_path(self, path: str) -> str:
        filename = os.path.splitext(os.path.basename(path))[0]
        return filename.replace("-", " ").replace("_", " ").strip().title() or "Untitled page"

    def _normalize_managed_page_path(self, value: str) -> str:
        if self._has_unsafe_page_segments(value):
            return ""
        path = self._normalize_page_path(value)
        if not path:
            return ""
        if not path.lower().endswith(".md"):
            path = f"{path}.md"
        if path.startswith(f"{self.GENERATED_FOLDER}/") or path.startswith("."):
            return ""
        return path

    def _parse_markdown_page(
        self,
        *,
        root_storage_key: str,
        storage_key: str,
        markdown: str,
        file_metadata: dict,
    ) -> dict:
        parsed = self.markdown_wiki_service.parse_frontmatter_document(markdown)
        frontmatter = parsed.get("frontmatter") if isinstance(parsed.get("frontmatter"), dict) else {}
        body = str(parsed.get("body") or "").strip()
        path = self._relative_path(root_storage_key, storage_key)
        title = self._page_title(path, body, frontmatter)
        summary = str(frontmatter.get("summary") or "").strip() or self._summary_from_body(body)
        slug = str(frontmatter.get("slug") or "").strip() or self.markdown_wiki_service.slugify(path.rsplit(".", 1)[0])
        status = self._normalize_page_status(frontmatter.get("status"))
        source_meta = {
            "frontmatter": frontmatter,
            "file_metadata": file_metadata,
            "checksum": hashlib.sha256(str(markdown or "").encode("utf-8")).hexdigest(),
        }
        return {
            "path": path,
            "slug": slug,
            "title": title,
            "summary": summary,
            "body_text": body,
            "source_storage_key": storage_key,
            "status": status,
            "tags": self._normalize_tags(frontmatter.get("tags")),
            "owner": str(frontmatter.get("owner") or "").strip() or None,
            "source_meta": self.markdown_wiki_service.make_json_safe(source_meta),
        }

    def _write_generated_index(self, company_short_name: str, wiki: KnowledgeWiki) -> str:
        pages = self.knowledge_wiki_repo.list_pages(wiki.id, include_archived=False, limit=self.MAX_PAGES)
        entries = [self.serialize_page(page, include_body=False) for page in pages]
        markdown = self.markdown_wiki_service.render_generic_index(entries, title=wiki.name)
        storage_key = self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.GENERATED_FOLDER,
            self.INDEX_FILENAME,
        )
        return self.markdown_wiki_service.write_markdown(company_short_name, storage_key, markdown)

    def _resolve_index_markdown(
        self,
        company_short_name: str,
        wiki: KnowledgeWiki,
        entries: list[dict],
    ) -> tuple[str, str]:
        authored_index_storage_key = self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.INDEX_FILENAME,
        )
        authored_index_markdown = self.markdown_wiki_service.read_optional_markdown(
            company_short_name,
            authored_index_storage_key,
        )
        if authored_index_markdown:
            return authored_index_markdown, authored_index_storage_key

        generated_index_storage_key = self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.GENERATED_FOLDER,
            self.INDEX_FILENAME,
        )
        return (
            self.markdown_wiki_service.render_generic_index(entries, title=wiki.name),
            generated_index_storage_key,
        )

    def _build_authored_index_entry(self, company_short_name: str, wiki: KnowledgeWiki) -> dict | None:
        authored_index_storage_key = self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.INDEX_FILENAME,
        )
        authored_index_markdown = self.markdown_wiki_service.read_optional_markdown(
            company_short_name,
            authored_index_storage_key,
        )
        if not authored_index_markdown:
            return None
        page = self._build_virtual_index_page(
            wiki,
            markdown=authored_index_markdown,
            source_storage_key=authored_index_storage_key,
            path=self.INDEX_FILENAME,
        )
        return {
            key: value
            for key, value in page.items()
            if key not in {"body_text", "frontmatter", "markdown"}
        }

    def _build_virtual_index_page(
        self,
        wiki: KnowledgeWiki,
        *,
        markdown: str,
        source_storage_key: str,
        path: str,
    ) -> dict:
        parsed = self.markdown_wiki_service.parse_frontmatter_document(markdown)
        frontmatter = parsed.get("frontmatter") if isinstance(parsed.get("frontmatter"), dict) else {}
        body = str(parsed.get("body") or "").strip()
        summary_fallback = wiki.description or ""
        return {
            "id": None,
            "wiki_id": wiki.id,
            "path": path,
            "slug": "index",
            "title": str(frontmatter.get("title") or wiki.name or wiki.wiki_key).strip(),
            "summary": str(frontmatter.get("summary") or summary_fallback or "").strip(),
            "source_storage_key": source_storage_key,
            "status": str(frontmatter.get("status") or "active").strip() or "active",
            "tags": self._normalize_tags(frontmatter.get("tags")),
            "owner": str(frontmatter.get("owner") or "").strip() or None,
            "last_synced_at": wiki.last_synced_at.isoformat() if wiki.last_synced_at else None,
            "updated_at": wiki.updated_at.isoformat() if wiki.updated_at else None,
            "body_text": body,
            "frontmatter": frontmatter,
            "markdown": markdown,
            "is_root_index": True,
        }

    def _resolve_unique_slug(self, wiki_id: int, slug: str, path: str) -> str:
        candidate = self.markdown_wiki_service.slugify(slug)
        existing = self.knowledge_wiki_repo.get_page_by_slug(wiki_id, candidate)
        if existing is None or existing.path == path:
            return candidate
        path_slug = self.markdown_wiki_service.slugify(path.rsplit(".", 1)[0])
        existing = self.knowledge_wiki_repo.get_page_by_slug(wiki_id, path_slug)
        if existing is None or existing.path == path:
            return path_slug
        suffix = hashlib.sha1(path.encode("utf-8")).hexdigest()[:8]
        return f"{path_slug[:70]}-{suffix}"

    def _index_source_display_path(self, wiki: KnowledgeWiki, source_storage_key: str) -> str:
        authored_index_storage_key = self.markdown_wiki_service.join_storage_path(
            wiki.root_storage_key,
            self.INDEX_FILENAME,
        )
        if source_storage_key == authored_index_storage_key:
            return self.INDEX_FILENAME
        return self.markdown_wiki_service.join_storage_path(self.GENERATED_FOLDER, self.INDEX_FILENAME)

    def _lint_wiki_pages(self, wiki: KnowledgeWiki, pages: list[KnowledgeWikiPage]) -> list[dict]:
        issues = []
        title_map: dict[str, list[KnowledgeWikiPage]] = {}
        targets = set()
        for page in pages:
            targets.add(self._normalize_page_path(page.path))
            targets.add(self.markdown_wiki_service.slugify(page.slug))
            targets.add(self._normalize_text(page.title))
            normalized_title = self._normalize_text(page.title)
            if normalized_title:
                title_map.setdefault(normalized_title, []).append(page)
            if not str(page.summary or "").strip():
                issues.append(self._lint_issue(wiki, page, "missing_summary", "Page has no summary."))
            if not (page.tags or []):
                issues.append(self._lint_issue(wiki, page, "missing_tags", "Page has no tags."))

        for title, candidates in title_map.items():
            if len(candidates) <= 1:
                continue
            for page in candidates:
                issues.append(
                    self._lint_issue(
                        wiki,
                        page,
                        "duplicate_title",
                        f"Page title duplicates another page: {title}.",
                    )
                )

        for page in pages:
            for target in self._extract_internal_link_targets(page.body_text or ""):
                resolved_target = self._resolve_internal_link_target(page.path, target)
                if self._link_target_exists(target, targets) or self._link_target_exists(resolved_target, targets):
                    continue
                issues.append(
                    self._lint_issue(
                        wiki,
                        page,
                        "broken_internal_link",
                        f"Internal link target not found: {target}.",
                    )
                )
        return issues

    @staticmethod
    def _lint_issue(wiki: KnowledgeWiki, page: KnowledgeWikiPage, issue_type: str, message: str) -> dict:
        return {
            "wiki_key": wiki.wiki_key,
            "page_id": page.id,
            "path": page.path,
            "issue_type": issue_type,
            "message": message,
        }

    def _extract_internal_link_targets(self, body: str) -> list[str]:
        targets = []
        for match in re.findall(r"\[\[([^\]]+)\]\]", str(body or "")):
            target = match.split("|", 1)[0].strip()
            if target:
                targets.append(target)
        for match in re.findall(r"\[[^\]]+\]\(([^)]+)\)", str(body or "")):
            target = match.split("#", 1)[0].split("?", 1)[0].strip()
            if not target or re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*:", target):
                continue
            if target.lower().endswith(".md"):
                targets.append(target)
        return targets

    def _resolve_internal_link_target(self, source_path: str, target: str) -> str:
        normalized_target = self._normalize_page_path(target)
        if not normalized_target or str(target or "").strip().startswith("/"):
            return self._collapse_relative_page_path(normalized_target)
        if "/" not in normalized_target and not normalized_target.lower().endswith(".md"):
            return normalized_target
        source_directory = PurePosixPath(self._normalize_page_path(source_path)).parent
        if str(source_directory) in {"", "."}:
            return self._collapse_relative_page_path(normalized_target)
        return self._collapse_relative_page_path(str(source_directory / normalized_target))

    def _link_target_exists(self, target: str, targets: set[str]) -> bool:
        normalized_path = self._normalize_page_path(target)
        if normalized_path in targets:
            return True
        if normalized_path and not normalized_path.endswith(".md") and f"{normalized_path}.md" in targets:
            return True
        slug = self.markdown_wiki_service.slugify(target.rsplit(".", 1)[0])
        if slug in targets:
            return True
        return self._normalize_text(target.rsplit(".", 1)[0]) in targets

    @classmethod
    def _normalize_allowed_wiki_keys(
        cls,
        allowed_wiki_keys: list[str] | set[str] | tuple[str, ...] | None,
    ) -> set[str] | None:
        if allowed_wiki_keys is None:
            return None
        if not isinstance(allowed_wiki_keys, (list, set, tuple)):
            return set()
        normalized = {
            cls.normalize_wiki_key(str(item or "").strip())
            for item in allowed_wiki_keys
        }
        return {item for item in normalized if item}

    def _score_page_match(self, normalized_query: str, query_tokens: set[str], page: KnowledgeWikiPage) -> float:
        if not normalized_query:
            return 1.0
        title = self._normalize_text(page.title)
        summary = self._normalize_text(page.summary)
        tags = self._normalize_text(" ".join(page.tags or []))
        body = self._normalize_text(page.body_text)
        haystack = f"{title} {summary} {tags} {body}".strip()
        if not haystack:
            return 0.0

        score = 0.0
        if normalized_query in title:
            score += 8.0
        if normalized_query in summary:
            score += 4.0
        if normalized_query in tags:
            score += 3.0
        if normalized_query in body:
            score += 1.0

        for token in query_tokens:
            if token in title:
                score += 3.0
            if token in summary:
                score += 2.0
            if token in tags:
                score += 2.0
            if token in body:
                score += 0.5
        return score

    @staticmethod
    def _normalize_root_storage_key(value: str) -> str:
        return str(value or "").strip().strip("/")

    @staticmethod
    def _normalize_page_path(value: str) -> str:
        path = str(value or "").strip().replace("\\", "/").strip("/")
        return str(PurePosixPath(path)) if path else ""

    @staticmethod
    def _has_unsafe_page_segments(value: str) -> bool:
        return any(
            part in {".", ".."}
            for part in str(value or "").replace("\\", "/").split("/")
        )

    @staticmethod
    def _collapse_relative_page_path(value: str) -> str:
        parts = []
        for part in str(value or "").strip().replace("\\", "/").strip("/").split("/"):
            if not part or part == ".":
                continue
            if part == "..":
                if parts:
                    parts.pop()
                continue
            parts.append(part)
        return "/".join(parts)

    def _relative_path(self, root_storage_key: str, storage_key: str) -> str:
        root = self._normalize_root_storage_key(root_storage_key)
        key = str(storage_key or "").strip().strip("/")
        if root and key.startswith(f"{root}/"):
            key = key[len(root) + 1:]
        return self._normalize_page_path(key)

    def _is_source_markdown_file(self, root_storage_key: str, storage_key: str) -> bool:
        path = self._relative_path(root_storage_key, storage_key)
        if not path.lower().endswith(".md"):
            return False
        parts = path.split("/")
        if not parts or parts[0].startswith("."):
            return False
        return path != self.INDEX_FILENAME

    @staticmethod
    def _file_metadata_unchanged(page: KnowledgeWikiPage, current_metadata: dict) -> bool:
        if not isinstance(current_metadata, dict) or not current_metadata:
            return False
        source_meta = page.source_meta if isinstance(page.source_meta, dict) else {}
        stored_file_meta = source_meta.get("file_metadata") if isinstance(source_meta.get("file_metadata"), dict) else {}
        if not stored_file_meta:
            return False
        for key in ("md5_hash", "crc32c"):
            current_val = str(current_metadata.get(key) or "").strip()
            stored_val = str(stored_file_meta.get(key) or "").strip()
            if current_val and stored_val:
                return current_val == stored_val
        current_size = current_metadata.get("size")
        stored_size = stored_file_meta.get("size")
        current_lm = str(current_metadata.get("last_modified") or "").strip()
        stored_lm = str(stored_file_meta.get("last_modified") or "").strip()
        if current_size is not None and stored_size is not None and current_lm and stored_lm:
            return str(current_size) == str(stored_size) and current_lm == stored_lm
        if current_size is not None and stored_size is not None:
            return str(current_size) == str(stored_size)
        return False

    @staticmethod
    def _normalize_tags(value: Any) -> list[str]:
        if isinstance(value, str):
            raw_tags = re.split(r"[,#]", value)
        elif isinstance(value, list):
            raw_tags = value
        else:
            raw_tags = []
        tags = []
        for tag in raw_tags:
            normalized = str(tag or "").strip().strip("#")
            if normalized and normalized not in tags:
                tags.append(normalized)
        return tags[:25]

    @staticmethod
    def _page_title(path: str, body: str, frontmatter: dict) -> str:
        title = str(frontmatter.get("title") or "").strip()
        if title:
            return title[:200]
        for line in body.splitlines():
            if line.startswith("# "):
                return line[2:].strip()[:200] or "Untitled page"
        filename = os.path.splitext(os.path.basename(path))[0]
        return filename.replace("-", " ").replace("_", " ").strip().title() or "Untitled page"

    @staticmethod
    def _summary_from_body(body: str) -> str:
        lines = []
        for line in str(body or "").splitlines():
            text = line.strip()
            if not text or text.startswith("#"):
                continue
            lines.append(text)
            if len(" ".join(lines)) >= 220:
                break
        return " ".join(lines)[:500]

    @staticmethod
    def _normalize_wiki_status(value: str | None) -> KnowledgeWikiStatus:
        normalized = str(value or "").strip().lower()
        for status in KnowledgeWikiStatus:
            if normalized == status.value:
                return status
        return KnowledgeWikiStatus.PUBLISHED

    @staticmethod
    def _normalize_page_status(value: str | None) -> KnowledgeWikiPageStatus:
        normalized = str(value or "").strip().lower()
        for status in KnowledgeWikiPageStatus:
            if normalized == status.value:
                return status
        return KnowledgeWikiPageStatus.PUBLISHED

    @staticmethod
    def _normalize_text(value: str | None) -> str:
        normalized = unicodedata.normalize("NFKD", str(value or "").strip().lower())
        normalized = "".join(char for char in normalized if not unicodedata.combining(char))
        normalized = re.sub(r"\s+", " ", normalized)
        return normalized.strip()

    @classmethod
    def _tokenize(cls, value: str | None) -> set[str]:
        return set(re.findall(r"[a-z0-9]+", cls._normalize_text(value)))

    def _get_company(self, company_short_name: str) -> Company | None:
        return self.profile_repo.get_company_by_short_name(company_short_name)

    def list_wiki_revisions(self, company_short_name: str, *, wiki_key: str, limit: int = 50) -> dict:
        """Latest revisions across every page of a wiki: its activity log."""
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found", "revisions": []}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        if not wiki:
            return {"status": "error", "error_message": "wiki not found", "revisions": []}
        revisions = self.knowledge_wiki_repo.list_page_revisions(wiki.id, limit=limit)
        return {
            "status": "success",
            "wiki": self.serialize_wiki(wiki),
            "revisions": [self.serialize_page_revision(revision) for revision in revisions],
        }

    def get_page_revision(self, company_short_name: str, *, wiki_key: str, revision_id: int) -> dict:
        """One revision with the markdown it recorded, to show or restore it."""
        company = self._get_company(company_short_name)
        if not company:
            return {"status": "error", "error_message": "company not found"}
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key))
        if not wiki:
            return {"status": "error", "error_message": "wiki not found"}
        revision = self.knowledge_wiki_repo.get_page_revision(wiki.id, revision_id) if isinstance(revision_id, int) else None
        if revision is None:
            return {"status": "error", "error_message": "revision not found"}
        return {
            "status": "success",
            "revision": {**self.serialize_page_revision(revision), "markdown": str(revision.markdown or "")},
        }

    def serialize_wiki(self, wiki: KnowledgeWiki) -> dict:
        authoring_mode = self.wiki_authoring_mode(wiki)
        return {
            "id": wiki.id,
            "wiki_key": wiki.wiki_key,
            "name": wiki.name,
            "description": wiki.description,
            "root_storage_key": wiki.root_storage_key,
            "status": wiki.status.value if hasattr(wiki.status, "value") else str(wiki.status),
            "settings": self._normalize_wiki_settings(
                wiki.settings if isinstance(wiki.settings, dict) else {},
                existing_settings=None,
                default_authoring_mode=authoring_mode,
            ),
            "authoring_mode": authoring_mode,
            "system_owner": self.wiki_system_owner(wiki),
            "editing_enabled": authoring_mode == self.AUTHORING_MODE_MANAGED,
            "storage_refresh_enabled": authoring_mode == self.AUTHORING_MODE_EXTERNAL_SYNC,
            "last_synced_at": wiki.last_synced_at.isoformat() if wiki.last_synced_at else None,
            "created_at": wiki.created_at.isoformat() if wiki.created_at else None,
            "updated_at": wiki.updated_at.isoformat() if wiki.updated_at else None,
        }

    @staticmethod
    def page_checksum(page: KnowledgeWikiPage | None) -> str | None:
        """SHA-256 of the page's markdown as last written; what `save_page` compares."""
        source_meta = page.source_meta if page is not None and isinstance(page.source_meta, dict) else {}
        checksum = str(source_meta.get("checksum") or "").strip()
        return checksum or None

    @staticmethod
    def audience_allows(page, audience_keys: list | None) -> bool:
        """Whether a page (or a serialized one) belongs to one of `audience_keys`; None allows all."""
        if audience_keys is None:
            return True
        key = page.get("audience_key") if isinstance(page, dict) else getattr(page, "audience_key", None)
        return (key or None) in audience_keys

    @classmethod
    def _audience_entries(cls, entries: list[dict], audience_keys: list | None) -> list[dict]:
        if audience_keys is None:
            return entries
        return [entry for entry in entries if cls.audience_allows(entry, audience_keys)]

    def set_page_audience(self, company_short_name: str, *, wiki_key: str, page_id: int,
                          audience_key: str | None) -> bool:
        """Sets a page's audience (Memoria, BL-010 Fase 3). True when the page exists."""
        company = self._get_company(company_short_name)
        wiki = self.knowledge_wiki_repo.get_wiki_by_key(company.id, self.normalize_wiki_key(wiki_key)) if company else None
        page = self.knowledge_wiki_repo.get_page_by_id(wiki.id, page_id) if wiki else None
        if page is None:
            return False
        page.audience_key = audience_key or None
        self.knowledge_wiki_repo.session.commit()
        return True

    @staticmethod
    def serialize_page(page: KnowledgeWikiPage, *, include_body: bool = False) -> dict:
        payload = {
            "id": page.id,
            "wiki_id": page.wiki_id,
            "path": page.path,
            "slug": page.slug,
            "title": page.title,
            "summary": page.summary or "",
            "source_storage_key": page.source_storage_key,
            "status": page.status.value if hasattr(page.status, "value") else str(page.status),
            "tags": page.tags or [],
            "audience_key": getattr(page, "audience_key", None),
            "owner": page.owner,
            "checksum": TenantWikiService.page_checksum(page),
            "last_synced_at": page.last_synced_at.isoformat() if page.last_synced_at else None,
            "updated_at": page.updated_at.isoformat() if page.updated_at else None,
        }
        if include_body:
            payload["body_text"] = page.body_text or ""
        return payload

    @staticmethod
    def serialize_page_revision(revision: KnowledgeWikiPageRevision) -> dict:
        markdown = str(revision.markdown or "")
        return {
            "id": revision.id,
            "wiki_id": revision.wiki_id,
            "page_id": revision.page_id,
            "action": revision.action,
            "path": revision.path,
            "previous_path": revision.previous_path,
            "title": revision.title,
            "checksum": revision.checksum,
            "edited_by": revision.edited_by,
            "change_summary": revision.change_summary,
            "metadata": revision.metadata_json or {},
            "markdown_size": len(markdown),
            "created_at": revision.created_at.isoformat() if revision.created_at else None,
        }

    @staticmethod
    def serialize_sync_run(run) -> dict:
        return {
            "id": run.id,
            "wiki_id": run.wiki_id,
            "status": run.status.value if hasattr(run.status, "value") else str(run.status),
            "pages_seen": run.pages_seen,
            "pages_indexed": run.pages_indexed,
            "pages_failed": run.pages_failed,
            "pages_skipped": run.pages_skipped,
            "errors": run.errors or [],
            "metadata": run.metadata_json or {},
            "started_at": run.started_at.isoformat() if run.started_at else None,
            "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        }


class AccessGate:
    """
    Decides whether one reader may see a page of one wiki, and says why not.

    It is callable, so it serves as the visibility filter for bulk work (the
    index, search) where only a yes or no is needed. For a single page,
    `denial_payload` turns the same decision into an answer the caller can hand
    to a model: which label the page needs, which ones the reader holds, and
    whether the reader is registered at all.

    Saying "forbidden" instead of "not found" makes a page's existence visible,
    which is deliberate. A denial that looks like a 404 protects the content but
    hides the mistake: a page classified more strictly than it should be is never
    reported, because nobody can tell there is anything to report.
    """

    BLOCKED_BY_LABELS = "labels"
    BLOCKED_BY_POLICY = "policy"

    def __init__(
        self,
        *,
        service: TenantWikiService,
        company_short_name: str,
        wiki: KnowledgeWiki,
        user_identifier: str | None,
        base_filter: Callable[[str], bool] | None,
        mode: str,
        user_labels: Any,
    ):
        self.service = service
        self.company_short_name = company_short_name
        self.wiki = wiki
        self.user_identifier = user_identifier
        self.base_filter = base_filter
        self.mode = mode
        self.user_labels = user_labels
        # Labels looked up one page at a time, until a second distinct page is
        # asked about; then the whole wiki's labels (path and labels only).
        self._access_tags_by_path: dict[str, list[str] | None] = {}
        self._access_tags_index: dict[str, list[str]] | None = None
        # One log line per call, not per page: a 1.268-page index would bury the
        # log. The full picture is the `wiki-access-check` report.
        self._logged = False

    def __call__(self, path: str) -> bool:
        if self.base_filter is not None and not self.base_filter(path):
            return False
        if self.service.page_is_visible(self._access_tags_for(path), self.user_labels):
            return True
        self._log_once(path)
        # dry_run computes the decision and reports it without applying it.
        return self.mode == TenantWikiService.ACCESS_MODE_DRY_RUN

    def denial_payload(self, path: str) -> dict:
        """
        Why this page was withheld, in a shape a model can act on.

        Never carries the title, the summary or the body: the caller already knew
        the path it asked for, and nothing else about the page needs to leak for
        the reader to know what to request.
        """
        payload = {
            "wiki_key": self.wiki.wiki_key,
            "path": path,
            "held_labels": sorted(self._comparable(self.user_labels)) if self.user_labels is not None else [],
        }

        if self.base_filter is not None and not self.base_filter(path):
            # A policy rule, not a label. Naming a label here would send the
            # reader to ask for a grant that would not change the outcome.
            return {
                **payload,
                "status": TenantWikiService.ACCESS_STATUS_FORBIDDEN,
                "blocked_by": self.BLOCKED_BY_POLICY,
                "reason": "an access policy blocks this path",
                "required_labels": [],
            }

        if self.user_labels is None:
            # Not "you lack permission": nobody knows yet. Telling the reader to
            # request a label during an outage of the access control service
            # sends them to ask for something they may already hold.
            return {
                **payload,
                "status": TenantWikiService.ACCESS_STATUS_UNAVAILABLE,
                "blocked_by": self.BLOCKED_BY_LABELS,
                "reason": "your access could not be verified right now; retry shortly",
                "required_labels": [],
            }

        required = sorted(self._comparable(self._access_tags_for(path)))
        if not required:
            # The page carries no labels at all, so it is unreadable for everyone.
            # That is a classification defect, not a permission decision, and it
            # is worth saying so plainly to whoever runs into it.
            return {
                **payload,
                "status": TenantWikiService.ACCESS_STATUS_FORBIDDEN,
                "blocked_by": self.BLOCKED_BY_LABELS,
                "reason": "this page carries no access labels, so no one can read it",
                "required_labels": [],
                "unlabelled_page": True,
            }

        if not self.user_labels:
            return {
                **payload,
                "status": TenantWikiService.ACCESS_STATUS_FORBIDDEN,
                "blocked_by": self.BLOCKED_BY_LABELS,
                "reason": "you hold no access labels for this knowledge base",
                "required_labels": required,
                "not_registered": True,
            }

        return {
            **payload,
            "status": TenantWikiService.ACCESS_STATUS_FORBIDDEN,
            "blocked_by": self.BLOCKED_BY_LABELS,
            "reason": "this page requires an access label you do not hold",
            "required_labels": required,
            "not_registered": False,
        }

    def _access_tags_for(self, path: str):
        """
        The page's labels; None for a path with no row, which denies.

        Reading one page asks about one path, so that path is looked up alone.
        Listing the home page or filtering search results asks about many, so
        the second distinct path loads the labels of the whole wiki in one query.
        Neither ever loads page bodies: the gate used to read every full row of
        the wiki on each `get_page`, and a burst of parallel reads of a large
        wiki saturated the database.
        """
        if self._access_tags_index is not None:
            return self._access_tags_index.get(path)
        if path in self._access_tags_by_path:
            return self._access_tags_by_path[path]
        repo = self.service.knowledge_wiki_repo
        if not self._access_tags_by_path:
            tags = repo.get_page_access_tags(self.wiki.id, path)
            self._access_tags_by_path[path] = tags
            return tags
        self._access_tags_index = repo.list_page_access_tags(
            self.wiki.id,
            limit=TenantWikiService.MAX_PAGES,
        )
        return self._access_tags_index.get(path)

    @staticmethod
    def _comparable(value: Any) -> set[str]:
        return TenantWikiService._comparable_labels(value)

    def _log_once(self, path: str) -> None:
        if self._logged:
            return
        self._logged = True
        logging.info(
            "Knowledge wiki access %s: company=%s wiki=%s user=%s labels=%s first_denied_path=%s",
            "would deny (dry_run)" if self.mode == TenantWikiService.ACCESS_MODE_DRY_RUN else "denied",
            self.company_short_name,
            self.wiki.wiki_key,
            self.user_identifier or "(none)",
            "unresolved" if self.user_labels is None else sorted(self._comparable(self.user_labels)),
            path,
        )
