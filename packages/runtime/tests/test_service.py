"""The service layer: lifecycle, registration, inspection, and the capability gate."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any

import pytest

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import ActorUnknownError, EvidenceRefusedError, IngestSpec, ResolvedConfig, VitruvioError, resolve
from vitruvio.runtime import BrainService, Capability, known_codes, report_for, translate
from vitruvio.runtime.assembly import build_indices


class TestLifecycle:
    def test_init_creates_a_layout_and_a_config(self, config, tmp_path: Path) -> None:
        result = BrainService(config).init()
        assert result["created"] is True
        assert (tmp_path / "brain" / "oci-layout").is_file()
        assert Path(result["config_file"]).is_file()

    def test_init_is_idempotent_and_does_not_clobber(self, config) -> None:
        service = BrainService(config)
        service.init()
        again = service.init()
        assert again["created"] is False

    def test_init_refuses_a_non_empty_directory_that_is_not_a_brain(self, tmp_path: Path) -> None:
        occupied = tmp_path / "occupied"
        occupied.mkdir()
        (occupied / "notes.txt").write_text("someone else's data")
        config = resolve(brain=occupied, actor_id="a@b.c", require_layout=False)
        with pytest.raises(VitruvioError, match="not empty"):
            BrainService(config).init()

    def test_init_records_a_path_relative_to_the_config_file(self, config) -> None:
        """An absolute path would break the moment the project is cloned elsewhere."""
        from vitruvio.kernel import load_project

        result = BrainService(config).init()
        project = load_project(Path(result["config_file"]))
        assert project.brain.path == "./brain"

    def test_an_empty_brain_verifies(self, service: BrainService) -> None:
        """A brain with no canonical evidence is empty, not broken."""
        result = service.verify()
        assert result["verified"] is True
        assert result["block_count"] == 0

    def test_state_reports_where_the_brain_came_from(self, service: BrainService) -> None:
        result = service.state()
        assert result["brain_origin"] == "flag"
        assert result["installed"] == []
        assert result["origin"] is None

    def test_history_is_empty_before_the_first_write(self, service: BrainService) -> None:
        assert service.history()["snapshots"] == []
        assert service.history()["total"] == 0


class TestRegistration:
    def test_register_creates_a_canonical_block_and_a_version(self, service: BrainService, source_file: Path) -> None:
        before = service.state()["snapshot"]["digest"]
        result = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        assert result["block_id"].startswith("sha256:")
        assert result["duplicate"] is False
        assert result["snapshot"] is not None

        state = service.state()
        assert state["snapshot"]["digest"] != before
        assert set(state["installed"]) == {"canonical", "provenance"}

    def test_registering_from_memory_touches_no_filesystem_path(self, service: BrainService) -> None:
        """The shape a caller elsewhere has: bytes, a media type, and an origin that means something to it."""
        evidence = Evidence.from_bytes(
            b"# Series de Fourier\n\nSenos y cosenos.\n",
            origin="https://example.org/fourier",
            media_type="text/markdown",
        )

        result = service.register(evidence)

        assert result["duplicate"] is False
        links = [row["record"] for row in service.related(result["block_id"])["records"]]
        assert any(record.get("origin") == "https://example.org/fourier" for record in links)

    def test_an_origin_is_never_invented_from_the_host(self, service: BrainService, source_file: Path) -> None:
        """The defect this seam exists for: a caller elsewhere would have had this machine's absolute path
        written into its provenance, permanently, as the thing a consumer audits."""
        registered = service.register(Evidence.from_bytes(b"x", origin="upload://1", media_type="text/plain"))

        links = [row["record"] for row in service.related(registered["block_id"])["records"]]
        origins = [record["origin"] for record in links if record.get("origin")]
        assert origins == ["upload://1"]
        assert not any(str(source_file.parent) in origin for origin in origins)

    def test_every_intake_records_the_metadata_the_evidence_carried(
        self, service: BrainService, source_file: Path
    ) -> None:
        """One input accepted a licence and a retention policy on every path, and each path built its own
        registration request: `replace` dropped the policy and `ingest_run` dropped both, so the same evidence
        produced different provenance depending on which operation took it."""
        first = Evidence.from_path(
            source_file, media_type="text/markdown", license="CC-BY-4.0", retention_policy="retain"
        )
        registered = service.register(first)
        replaced = service.replace(
            Evidence.from_bytes(
                b"# Series de Fourier\n\nSegunda edicion.\n",
                origin="https://example.org/fourier",
                media_type="text/markdown",
                license="CC-BY-4.0",
                retention_policy="retain",
            ),
            supersedes=registered["block_id"],
        )
        ingested = service.ingest_run(
            Evidence.from_bytes(
                b"# Series de Fourier\n\nTercera edicion.\n",
                origin="https://example.org/fourier-3",
                media_type="text/markdown",
                license="CC-BY-4.0",
                retention_policy="retain",
            ),
            proposer="structure",
            dry_run=True,
        )

        for block in (registered["block_id"], replaced["block_id"], ingested["registration"]["block_id"]):
            record = next(row["record"] for row in service.related(block)["records"] if row["record"].get("license"))
            assert (record["license"], record["retention_policy"]) == ("CC-BY-4.0", "retain")

    def test_evidence_over_the_declared_ceiling_is_refused(self, config: ResolvedConfig) -> None:
        """Declared on the brain, enforced in the runtime, so bytes assembled in memory cannot exceed what a
        file may not."""
        bounded = config.model_copy(
            update={"project": config.project.model_copy(update={"ingest": IngestSpec(max_bytes=8)})}
        )
        service = BrainService(bounded)

        with pytest.raises(EvidenceRefusedError, match="over the declared max_bytes"):
            service.register(Evidence.from_bytes(b"x" * 9, origin="upload://1", media_type="text/plain"))

    def test_re_registering_identical_bytes_is_a_no_op(self, service: BrainService, source_file: Path) -> None:
        """Identity is derived from content, so the second call mints no version."""
        first = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        second = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        assert second["block_id"] == first["block_id"]
        assert second["duplicate"] is True
        assert second["snapshot"] is None

    def test_a_registered_block_proves_into_its_module_root(self, service: BrainService, source_file: Path) -> None:
        registered = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        proof = service.prove(registered["block_id"], "canonical")
        assert proof["verified"] is True
        assert proof["root"] == service.roots()["roots"]["canonical"]

    def test_a_registered_block_resolves_to_bytes_that_hash_to_its_identity(
        self, service: BrainService, source_file: Path
    ) -> None:
        registered = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        block = service.resolve(registered["block_id"])
        assert block["memory_type"] == "canonical"
        assert block["payload"]["media_type"] == "text/markdown"
        assert block["payload"]["size"] == source_file.stat().st_size

    def test_replace_records_a_supersession_without_removing_the_old_block(
        self, service: BrainService, source_file: Path, tmp_path: Path
    ) -> None:
        first = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        newer = tmp_path / "fourier-2nd.md"
        newer.write_text("# Series de Fourier, segunda edicion\n", encoding="utf-8")

        result = service.replace(Evidence.from_path(newer, media_type="text/markdown"), supersedes=first["block_id"])
        assert result["block_id"] != first["block_id"]
        # The old block stays in the composition and keeps proving: what changed is precedence.
        assert service.prove(first["block_id"], "canonical")["verified"] is True

    def test_writing_without_an_actor_is_refused(self, tmp_path: Path, source_file: Path) -> None:
        config = resolve(brain=tmp_path / "anon", require_layout=False)
        service = BrainService(config)
        service.init()
        with pytest.raises(ActorUnknownError):
            service.register(Evidence.from_path(source_file, media_type="text/markdown"))

    def test_reading_without_an_actor_is_allowed(self, tmp_path: Path) -> None:
        """Inspecting someone else's brain attributes nothing, so it must not require an identity."""
        config = resolve(brain=tmp_path / "anon", require_layout=False)
        service = BrainService(config)
        service.init()
        assert service.verify()["verified"] is True

    def test_markdown_registers_with_the_suggested_view_by_default(
        self, service: BrainService, source_file: Path
    ) -> None:
        """The documented first-user flow -- register, index, search -- found nothing: `register` ran no pipeline
        unless named one, while `ingest run` picked the one suggested for the media type. One policy now."""
        result = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        assert result["pipeline"] == "markdown"
        assert service.resolve(result["block_id"])["payload"]["normalized_view"] is not None

    def test_none_registers_the_bytes_without_a_view(self, service: BrainService, source_file: Path) -> None:
        result = service.register(Evidence.from_path(source_file, media_type="text/markdown", normalize_with="none"))
        assert result["pipeline"] is None
        assert service.resolve(result["block_id"])["payload"].get("normalized_view") is None

    def test_implicit_and_explicit_pipelines_yield_one_identity(self, service: BrainService, source_file: Path) -> None:
        first = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        second = service.register(
            Evidence.from_path(source_file, media_type="text/markdown", normalize_with="markdown")
        )
        assert second["block_id"] == first["block_id"]
        assert second["duplicate"] is True

    def test_a_different_pipeline_is_a_different_block(self, service: BrainService, source_file: Path) -> None:
        """The view is part of the identity, so the same bytes with no view are a second block, not a duplicate."""
        with_view = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        without = service.register(Evidence.from_path(source_file, media_type="text/markdown", normalize_with="none"))
        assert without["block_id"] != with_view["block_id"]
        assert without["duplicate"] is False

    def test_replace_applies_the_same_default(self, service: BrainService, source_file: Path, tmp_path: Path) -> None:
        first = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        newer = tmp_path / "second.md"
        newer.write_text("# Segunda edicion\n", encoding="utf-8")
        result = service.replace(Evidence.from_path(newer, media_type="text/markdown"), supersedes=first["block_id"])
        assert result["pipeline"] == "markdown"


class TestInspection:
    def test_resolvability_is_intact_for_a_freshly_written_brain(
        self, service: BrainService, source_file: Path
    ) -> None:
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        report = service.resolvability()
        assert report["intact"] is True
        assert report["counts"]["resolvable"]["canonical"] == 1

    def test_module_reports_its_shape_and_truncates_its_sample(self, service: BrainService, source_file: Path) -> None:
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        module = service.module("canonical", limit=0)
        assert module["block_count"] == 1
        assert module["block_ids"] == []
        assert module["truncated"] is True

    def test_an_unknown_memory_type_lists_the_valid_ones(self, service: BrainService) -> None:
        with pytest.raises(VitruvioError, match="procedural"):
            service.module("semantics")

    def test_a_malformed_block_id_is_a_usage_error_not_a_crash(self, service: BrainService) -> None:
        with pytest.raises(VitruvioError) as caught:
            service.resolve("not-a-digest")
        assert caught.value.code != "INTERNAL"


class TestMatchContent:
    """Each memory type answers with its own payload vocabulary, and a filtered search shows the index it used."""

    @pytest.fixture
    def derived(self, service: BrainService, source_file: Path) -> BrainService:
        from boltzmann.blocks.memory_type import MemoryType
        from boltzmann.identity.digest import BlockId
        from boltzmann.ingest.proposer import Candidate, CandidateSet

        registered = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        brain = service.brain(Capability.WRITE)
        source = BlockId.parse(registered["block_id"])
        task = brain.define_task(source, allowed=[MemoryType.SEMANTIC, MemoryType.EPISODIC, MemoryType.PROCEDURAL])
        payloads: dict[MemoryType, dict[str, Any]] = {
            MemoryType.SEMANTIC: {
                "kind": "fact",
                "label": "Coeficientes de Fourier",
                "subject": "senales",
                "statement": "Los coeficientes salen de integrales sobre el periodo.",
                "relations": [{"predicate": "part_of", "target": str(source)}],
            },
            MemoryType.EPISODIC: {
                "summary": "Clase sobre series de Fourier",
                "occurred_at": "2026-03-01T10:00:00Z",
                "context": "aula 3",
            },
            MemoryType.PROCEDURAL: {
                "label": "Calcular coeficientes de Fourier",
                "goal": "Obtener a_n y b_n",
                "steps": [{"action": "Integrar f(x) cos(nx) sobre el periodo"}, {"action": "Dividir por pi"}],
            },
        }
        candidates = CandidateSet(
            task_id=task.task_id,
            candidates=[
                Candidate(memory_type=kind, evidence=[source], locator="p1", payload=payload)
                for kind, payload in payloads.items()
            ],
        )
        brain.commit(brain.validate(candidates, task))
        return service

    def test_each_memory_type_answers_with_its_own_vocabulary(self, derived: BrainService) -> None:
        """What a reader may expect of ``content`` follows from ``memory_type`` and from nothing else in the match."""
        semantic = derived.search("coeficientes fourier", memory_types=["semantic"])["matches"][0]
        assert semantic["memory_type"] == "semantic"
        assert semantic["content"]["relations"][0]["predicate"] == "part_of"

        episodic = derived.search("clase fourier", memory_types=["episodic"])["matches"][0]
        assert episodic["memory_type"] == "episodic"
        assert episodic["content"]["context"] == "aula 3"

        procedural = derived.search("coeficientes", memory_types=["procedural"])["matches"][0]
        assert procedural["memory_type"] == "procedural"
        assert procedural["content"]["steps"][0]["action"] == "Integrar f(x) cos(nx) sobre el periodo"

    def test_a_time_filtered_search_shows_the_ordered_index_window(self, derived: BrainService) -> None:
        derived.index_build()

        result = derived.search(
            "clase fourier",
            memory_types=["episodic"],
            since="2026-01-01T00:00:00Z",
            until="2026-12-31T00:00:00Z",
            diagnostics=True,
        )

        assert "btree" in result["plan"]["indices_consulted"]["episodic"]
        [window] = result["diagnostics"]["btree"]["scopes"]
        assert (window["scope"], window["key"]) == ("episodic", "occurred_at")
        assert [entry["selected"] for entry in window["entries"]] == [True]

    def test_date_only_window_uses_ordered_scan_without_query_text(self, derived: BrainService) -> None:
        derived.index_build()
        result = derived.search("", memory_types=["episodic"], since="2026-01-01", until="2026-12-31")
        assert result["matches"]
        assert any(node["op"] == "DateScan" for node in result["plan"]["operators"])

    @pytest.mark.parametrize("analyze", [False, True])
    def test_explain_accepts_the_same_calendar_bounds_as_search(self, derived: BrainService, analyze: bool) -> None:
        derived.index_build()
        explanation = derived.explain(
            "", memory_types=["episodic"], since="2026-01-01", until="2026-12-31", analyze=analyze
        )
        assert any(node["op"] == "DateScan" for node in explanation["chosen"]["operators"])


class TestSearch:
    def test_search_returns_a_verified_bundle_and_never_prose(self, service: BrainService, source_file: Path) -> None:
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        bundle = service.search("fourier")
        assert "answer" not in bundle
        assert bundle["matches"], "a bundle with the right shape and no matches is what issue #52 looked like"
        assert bundle["all_verified"] is True
        assert isinstance(bundle["verified_against"], dict)

    def test_registered_markdown_is_found_by_its_content_without_an_index(
        self, service: BrainService, source_file: Path
    ) -> None:
        """Issue #52: the exhaustive scan is the plan a small brain gets, and it used to read only the media type."""
        registered = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        found = {match["block_id"] for match in service.search("fourier")["matches"]}
        assert registered["block_id"] in found

    def test_registered_markdown_is_found_by_its_content_after_an_index_build(
        self, service: BrainService, source_file: Path
    ) -> None:
        """Every generator observes the same text, so the answer does not depend on which one the planner picks."""
        registered = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        service.index_build()
        for kwargs in ({}, {"mode": "lexical"}, {"memory_types": ["canonical"]}):
            found = {match["block_id"] for match in service.search("fourier", **kwargs)["matches"]}
            assert registered["block_id"] in found, kwargs

    def test_no_match_is_an_answer_rather_than_an_error(self, service: BrainService) -> None:
        bundle = service.search("something this brain has never held")
        assert bundle["matches"] == []

    def test_scores_stay_strings(self, service: BrainService, source_file: Path) -> None:
        """The protocol renders a score as a decimal string; parsing it would invent precision."""
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        for match in service.search("markdown", memory_types=["canonical"])["matches"]:
            assert isinstance(match["score"], str)

    def test_visual_diagnostics_are_opt_in_and_share_the_executed_plan(
        self, service: BrainService, source_file: Path
    ) -> None:
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        ordinary = service.search("fourier")
        visual = service.search("fourier", diagnostics=True)
        assert "diagnostics" not in ordinary
        assert visual["plan"]["operators"], "the service carries the operators from the search that just ran"
        assert visual["diagnostics"].keys() == {"graph", "vector", "btree"}
        assert all("selected" in visual["diagnostics"][kind] for kind in ("graph", "vector", "btree"))

    def test_a_time_filter_cannot_admit_a_block_without_a_timestamp(
        self, service: BrainService, source_file: Path
    ) -> None:
        service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        assert service.search("fourier", since="2026-01-01T00:00:00Z")["matches"] == []

    def test_time_filtering_happens_before_the_result_limit(self, service: BrainService, source_file: Path) -> None:
        """Out-of-window leaders must not spend the reserve and hide a later valid episode."""
        from boltzmann.blocks.memory_type import MemoryType
        from boltzmann.identity.digest import BlockId
        from boltzmann.ingest.proposer import Candidate, CandidateSet

        registered = service.register(Evidence.from_path(source_file, media_type="text/markdown"))
        brain = service.brain(Capability.WRITE)
        source = BlockId.parse(registered["block_id"])
        task = brain.define_task(source, allowed=[MemoryType.EPISODIC])
        candidates = CandidateSet(
            task_id=task.task_id,
            candidates=[
                Candidate(
                    memory_type=MemoryType.EPISODIC,
                    evidence=[source],
                    locator=f"episode:{position}",
                    payload={
                        "summary": "fourier",
                        "occurred_at": (
                            "2026-07-01T00:00:00Z" if position == 5 else f"2026-01-{position + 1:02d}T00:00:00Z"
                        ),
                    },
                )
                for position in range(6)
            ],
        )
        brain.commit(brain.validate(candidates, task))

        result = service.search(
            "fourier",
            memory_types=["episodic"],
            since="2026-06-01T00:00:00Z",
            limit=1,
        )
        occurred = [
            match["content"]["occurred_at"] for match in result["matches"] if match["memory_type"] == "episodic"
        ]
        assert occurred == ["2026-07-01T00:00:00Z"]

        calendar = service.search("", memory_types=["episodic"], since="2026-01-01", until="2026-12-31")
        dates = [match["content"]["occurred_at"] for match in calendar["matches"] if match["memory_type"] == "episodic"]
        assert dates == sorted(dates, reverse=True)


class TestCapabilityGate:
    def test_inspect_registers_no_index(self, config) -> None:
        """The gate that keeps `brain state` from importing torch. See assembly.py."""
        assert build_indices(config, Capability.INSPECT) is None

    def test_retrieve_registers_the_configured_indices(self, config) -> None:
        assert build_indices(config, Capability.RETRIEVE) is not None

    def test_an_inspect_operation_does_not_import_an_embedder(self, service: BrainService) -> None:
        """Asserted on sys.modules rather than by timing, so it cannot pass by being fast on a good day."""
        for module in ("torch", "sentence_transformers"):
            sys.modules.pop(module, None)
        service.state()
        service.verify()
        assert "torch" not in sys.modules
        assert "sentence_transformers" not in sys.modules


class TestErrorMapping:
    def test_every_sdk_error_maps_to_something_other_than_internal(self) -> None:
        """Reaching INTERNAL means a bug in vitruvio, so no protocol failure may land there."""
        from boltzmann.exceptions import (
            BlockNotFoundError,
            DistributionError,
            QueryError,
            RetentionPolicyError,
            ValidationError,
        )

        for error in (
            RetentionPolicyError("no"),
            ValidationError("no"),
            BlockNotFoundError("no"),
            DistributionError("no"),
            QueryError("no"),
        ):
            assert report_for(error).code != "INTERNAL"

    def test_a_policy_refusal_is_not_retryable_and_a_registry_failure_is(self) -> None:
        """The column a caller acts on: an agent that retries a policy refusal is an agent in a loop."""
        from boltzmann.exceptions import DistributionError, RetentionPolicyError

        assert report_for(RetentionPolicyError("no")).retryable is False
        assert report_for(DistributionError("no")).retryable is True

    def test_translate_preserves_the_original_message(self) -> None:
        from boltzmann.exceptions import BlockNotFoundError

        translated = translate(BlockNotFoundError("sha256:abc is not held"))
        assert "sha256:abc" in translated.message
        assert translated.code == "BLOCK_NOT_FOUND"

    def test_a_vitruvio_error_passes_through_unchanged(self) -> None:
        original = VitruvioError("mine", hint="do this")
        assert translate(original) is original

    def test_retryability_survives_translation(self) -> None:
        """A registry timeout is retryable in the table, and was reported as permanent the moment it crossed
        `translate()`: the wrapper carried code and exit status but not this, and `report_for` assumed false for
        anything native. The one column an automated caller acts on, lost on the seam every registry call crosses."""
        from boltzmann.exceptions import DistributionError, RetentionPolicyError

        assert translate(DistributionError("timeout")).retryable is True
        assert report_for(translate(DistributionError("timeout"))).retryable is True
        assert report_for(translate(RetentionPolicyError("no"))).retryable is False

    def test_every_mapped_family_round_trips_through_translate(self) -> None:
        """Table-driven over the whole mapping: whatever `report_for` says about an SDK error it must also say
        about the translated one -- code, exit status, HTTP status, retryability and hint."""
        from boltzmann.exceptions import LostPublishError
        from pydantic import ValidationError as PydanticValidationError

        from vitruvio.runtime.mapping import _TABLE

        for kind, _ in _TABLE:
            error: BaseException
            if kind is PydanticValidationError:
                error = PydanticValidationError.from_exception_data("x", [])
            elif kind is LostPublishError:
                error = LostPublishError("x", published="sha256:a", observed="sha256:b")
            else:
                error = kind("x")
            direct = report_for(error)
            wrapped = report_for(translate(error))
            assert wrapped == direct, f"{kind.__name__}: {direct} became {wrapped}"

    def test_a_native_error_is_not_retryable_unless_its_family_says_so(self) -> None:
        """False by default -- a usage error fails identically next time -- and true where the class's own docstring
        says "try again later", which is `SourceError`'s whole distinction from `SourceUnavailableError`."""
        from vitruvio.kernel import SourceError, UsageError

        assert report_for(UsageError("no")).retryable is False
        assert report_for(SourceError("host down")).retryable is True

    def test_codes_are_unique_and_documented(self) -> None:
        codes = list(known_codes())
        assert len(codes) == len(set(codes))
        assert "POLICY_REFUSED" in codes


def test_staged_registration_identity(service: BrainService, source_file: Path) -> None:
    """A staging directory must never affect deduplication or provenance."""
    from vitruvio.ingest.staging import stage_path

    with stage_path(source_file, origin="upload://original") as staged:
        result = service.register(staged)
    original = service.register(Evidence.from_path(source_file, origin="upload://original"))
    assert result["block_id"] == original["block_id"]
    assert original["duplicate"] is True


def test_staged_large_file(service: BrainService, tmp_path: Path) -> None:
    """Exercise the incremental path once the SDK exposes it and guard the legacy limit."""
    from boltzmann.brain import Brain

    from vitruvio.ingest.staging import MIB, stage_path
    from vitruvio.kernel import EvidenceRefusedError

    path = tmp_path / "synthetic.bin"
    with path.open("wb") as output:
        output.truncate(17 * MIB)
    with stage_path(path) as staged:
        if hasattr(Brain, "register_stream"):
            assert service.register(staged)["duplicate"] is False
        else:
            with pytest.raises(EvidenceRefusedError, match="register_stream"):
                service.register(staged)


@pytest.mark.parametrize("change", ["same-size", "shorter", "symlink"])
def test_changed_snapshot_never_commits(service: BrainService, tmp_path: Path, change: str) -> None:
    from vitruvio.ingest.staging import MIB, stage_path
    from vitruvio.kernel import EvidenceRefusedError

    original = tmp_path / "source.bin"
    original.write_bytes(b"a" * (MIB + 1))
    before = service.verify()["block_count"]
    with stage_path(original) as staged:
        if change == "symlink":
            staged.path.unlink()
            staged.path.symlink_to(original)
        else:
            staged.path.chmod(0o600)
            with staged.path.open("r+b") as output:
                if change == "same-size":
                    output.seek(MIB)
                    output.write(b"b")
                else:
                    output.truncate(MIB)
        with pytest.raises(EvidenceRefusedError, match="staged evidence"):
            service.register(staged)
    assert service.verify()["block_count"] == before


@pytest.mark.parametrize("size", [40, 200])
def test_large_pdf_preserves_original_without_in_memory_normalization(
    service: BrainService, tmp_path: Path, size: int
) -> None:
    from boltzmann.brain import Brain

    from vitruvio.ingest.staging import MIB, stage_path

    if not hasattr(Brain, "register_stream"):
        pytest.skip("requires streaming SDK from #148")
    path = tmp_path / "large.pdf"
    with path.open("wb") as output:
        output.write(b"%PDF-1.7")
        output.truncate(size * MIB)
    with stage_path(path) as staged:
        result = service.register(staged)
        assert result["pipeline"] is None
        assert service.resolve(result["block_id"])["payload"]["blob"] == "sha256:" + staged.sha256
