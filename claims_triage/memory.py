"""Long-term memory: a JSON file of past claim outcomes keyed by policy number.

It survives across separate runs of the program, which is what lets the Adjuster Briefing
Agent say "this policyholder had a similar water damage claim 6 months ago".
Short-term memory is the per-session agent thread (see agents/backends.py).
"""
from __future__ import annotations

import json
import os
import shutil
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Any

from .observability import get_logger

log = get_logger("memory")


class LongTermMemory:
    """JSON-file store (default; no Azure needed)."""

    backend = "json"

    def __init__(self, path: Path):
        self.path = path
        self._data: dict[str, Any] = {"policies": {}}
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            log.info("long-term memory: no store yet at %s, starting empty", self.path)
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("policies"), dict):
                raise ValueError("unexpected structure")
            self._data = data
            count = sum(len(v) for v in self._data["policies"].values())
            log.info("long-term memory: loaded %d claim records from %s", count, self.path)
        except (json.JSONDecodeError, ValueError) as exc:
            backup = self.path.with_suffix(".corrupt.json")
            shutil.copyfile(self.path, backup)
            log.warning("long-term memory file is corrupt (%s); backed up to %s and starting empty", exc, backup)

    def _save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=self.path.parent, suffix=".tmp")
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(self._data, fh, indent=2)
        os.replace(tmp, self.path)  # atomic: a crash never leaves a half-written store

    def history(self, policy_number: str, exclude_claim_id: str | None = None) -> list[dict[str, Any]]:
        records = self._data["policies"].get((policy_number or "").upper(), [])
        return [r for r in records if r.get("claim_id") != exclude_claim_id]

    def find_claim(self, claim_id: str) -> dict[str, Any] | None:
        for records in self._data["policies"].values():
            for record in records:
                if record.get("claim_id") == claim_id:
                    return record
        return None

    def upsert(self, record: dict[str, Any]) -> None:
        policy = (record.get("policy_number") or "UNKNOWN").upper()
        record = {**record, "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        records = self._data["policies"].setdefault(policy, [])
        records[:] = [r for r in records if r.get("claim_id") != record.get("claim_id")]
        records.append(record)
        records.sort(key=lambda r: r.get("loss_date") or "")
        self._save()
        log.info("long-term memory: saved outcome for %s (policy %s)", record.get("claim_id"), policy)

    def clear(self) -> None:
        self._data = {"policies": {}}
        self._save()


def months_between(earlier: str, later: str) -> float:
    a, b = date.fromisoformat(earlier), date.fromisoformat(later)
    return round((b - a).days / 30.44, 1)


MEMORY_FIELDS = ("claim_id", "policy_number", "claim_type", "loss_date", "claim_amount", "description",
                 "recommended_action", "final_action", "decided_by", "reasons", "rule_ids", "batch_id", "recorded_at")


class AzureSearchMemory:
    """Long-term memory in an Azure AI Search index (`claims-memory`), one document per claim.

    Same interface as LongTermMemory. History lookups are filter queries on policy_number;
    `description` is full-text searchable so an adjuster could also search past claims by wording.
    """

    backend = "azure_ai_search"

    def __init__(self, settings: Any):
        from .azure_clients import search_client

        self.client = search_client(settings, settings.search_memory_index)
        self.index_name = settings.search_memory_index
        count = self.client.get_document_count()
        log.info("long-term memory: Azure AI Search index '%s' (%d claim records)", self.index_name, count)

    @staticmethod
    def _to_doc(record: dict[str, Any]) -> dict[str, Any]:
        doc = {k: record.get(k) for k in MEMORY_FIELDS}
        amount = doc["claim_amount"]
        doc["claim_amount"] = float(amount) if isinstance(amount, (int, float)) and not isinstance(amount, bool) else None
        doc["reasons"] = [str(r) for r in (doc["reasons"] or [])]
        doc["rule_ids"] = [str(r) for r in (doc["rule_ids"] or [])]
        return doc

    @staticmethod
    def _from_doc(doc: dict[str, Any]) -> dict[str, Any]:
        return {k: doc.get(k) for k in MEMORY_FIELDS}

    def history(self, policy_number: str, exclude_claim_id: str | None = None) -> list[dict[str, Any]]:
        policy = (policy_number or "").upper().replace("'", "''")
        results = self.client.search(search_text="*", filter=f"policy_number eq '{policy}'", order_by=["loss_date asc"], top=1000)
        return [self._from_doc(d) for d in results if d["claim_id"] != exclude_claim_id]

    def find_claim(self, claim_id: str) -> dict[str, Any] | None:
        from azure.core.exceptions import ResourceNotFoundError

        try:
            return self._from_doc(self.client.get_document(key=claim_id))
        except ResourceNotFoundError:
            return None

    def upsert(self, record: dict[str, Any]) -> None:
        record = {**record, "policy_number": (record.get("policy_number") or "UNKNOWN").upper(),
                  "recorded_at": datetime.now(timezone.utc).isoformat(timespec="seconds")}
        result = self.client.merge_or_upload_documents([self._to_doc(record)])[0]
        if not result.succeeded:
            raise RuntimeError(f"memory upsert failed for {record.get('claim_id')}: {result.error_message}")
        log.info("long-term memory: saved outcome for %s (policy %s) to index '%s'", record.get("claim_id"), record["policy_number"], self.index_name)

    def clear(self) -> None:
        keys = [{"claim_id": d["claim_id"]} for d in self.client.search(search_text="*", select=["claim_id"], top=1000)]
        if keys:
            self.client.delete_documents(keys)
        log.info("long-term memory: deleted %d record(s) from index '%s'", len(keys), self.index_name)


def build_memory_index(settings: Any) -> Any:
    from azure.search.documents.indexes.models import (SearchableField, SearchFieldDataType, SearchIndex,
                                                       SimpleField)

    s = SearchFieldDataType
    fields = [
        SimpleField(name="claim_id", type=s.String, key=True, filterable=True),
        SimpleField(name="policy_number", type=s.String, filterable=True, facetable=True),
        SimpleField(name="claim_type", type=s.String, filterable=True, facetable=True),
        SimpleField(name="loss_date", type=s.String, filterable=True, sortable=True),
        SimpleField(name="claim_amount", type=s.Double, filterable=True, sortable=True),
        SearchableField(name="description", type=s.String),
        SimpleField(name="recommended_action", type=s.String, filterable=True, facetable=True),
        SimpleField(name="final_action", type=s.String, filterable=True, facetable=True),
        SimpleField(name="decided_by", type=s.String),
        SearchableField(name="reasons", collection=True, type=s.String),
        SimpleField(name="rule_ids", type=s.Collection(s.String), filterable=True, facetable=True),
        SimpleField(name="batch_id", type=s.String, filterable=True),
        SimpleField(name="recorded_at", type=s.String, sortable=True),
    ]
    return SearchIndex(name=settings.search_memory_index, fields=fields)


def make_memory(settings: Any) -> Any:
    if settings.memory_backend == "azure_ai_search":
        return AzureSearchMemory(settings)
    return LongTermMemory(settings.memory_path)
