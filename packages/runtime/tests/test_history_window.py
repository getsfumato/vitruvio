"""The history audit costs what it returns.

A row of ``history`` is not a lookup: it authenticates one snapshot against the trust root in force at its position
and verifies the brain as it stood there. A forge that asked for the three newest rows of a brain with 338 snapshots
waited minutes, because all 338 were audited and then 335 were thrown away. What is pinned here is that the window
bounds the *work*, that paging returns exactly the rows the unwindowed call would, and that sharing the hashing
across snapshots asserts no less than the SDK's own verification does.
"""

from __future__ import annotations

import itertools
from collections import Counter
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import boltzmann.module.snapshot as snapshot_module
import pytest
from boltzmann.brain import Brain
from boltzmann.identity.digest import BlockId, Digest
from boltzmann.identity.time import utc_timestamp
from boltzmann.module.snapshot import Snapshot
from boltzmann.store.oci_layout import OciLayoutStore

from vitruvio.ingest.evidence import Evidence
from vitruvio.kernel import UsageError, resolve
from vitruvio.runtime import BrainService
from vitruvio.runtime.authorship import AuthorshipAudit

SNAPSHOTS = 8
AUDIT_STEPS = ("participants", "authenticate", "integrity")


@pytest.fixture
def long_history(service: BrainService, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> BrainService:
    """A brain several commits deep: one registration, and so one snapshot, per source.

    The SDK stamps a snapshot to the second and the audit orders by that stamp, so eight commits made inside one
    second would be ordered by digest. A clock that ticks once per snapshot gives them the order a real history has,
    where HEAD-first and the SDK's retained order agree.
    """
    start = datetime.now(UTC) + timedelta(minutes=1)
    ticks = itertools.count()
    monkeypatch.setattr(snapshot_module, "utc_timestamp", lambda: utc_timestamp(start + timedelta(seconds=next(ticks))))
    for number in range(SNAPSHOTS):
        source = tmp_path / f"fixture-{number}.md"
        source.write_text(f"# Fixture {number}\n\nID-{number}.\n", encoding="utf-8")
        service.register(Evidence.from_path(source, media_type="text/markdown"))
    return service


@pytest.fixture
def audited(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """Which snapshots each step of the audit was asked about, in order, across every audit built from here on."""
    seen: dict[str, list[str]] = {step: [] for step in AUDIT_STEPS}

    def spy(step: str) -> Callable[[AuthorshipAudit, Snapshot], Any]:
        original = getattr(AuthorshipAudit, step)

        def wrapper(audit: AuthorshipAudit, snapshot: Snapshot) -> Any:
            seen[step].append(str(snapshot.digest))
            return original(audit, snapshot)

        return wrapper

    for step in AUDIT_STEPS:
        monkeypatch.setattr(AuthorshipAudit, step, spy(step))
    return seen


def blob(brain: Brain, digest: Digest) -> Path:
    """Where the layout keeps one object, for the tests that lose or damage it on purpose."""
    store = brain.store
    assert isinstance(store, OciLayoutStore)
    return store.blobs_dir / digest.hex


def digests(rows: list[dict[str, Any]]) -> list[str]:
    return [str(row["digest"]) for row in rows]


def reset(seen: dict[str, list[str]]) -> None:
    for calls in seen.values():
        calls.clear()


class TestTheWindowBoundsTheWork:
    def test_a_limit_audits_only_the_rows_it_returns(
        self, long_history: BrainService, audited: dict[str, list[str]]
    ) -> None:
        """The case that took minutes: three rows asked for, three snapshots audited, however long the history."""
        everything = long_history.history()
        assert len(everything["commits"]) == SNAPSHOTS
        reset(audited)

        page = long_history.history(limit=3)

        assert page["commits"] == everything["commits"][:3]
        assert page["commits"][0]["head"] is True
        for step in AUDIT_STEPS:
            assert audited[step] == digests(page["commits"]), step

    def test_the_whole_history_is_still_described_around_a_window(self, long_history: BrainService) -> None:
        """A pager needs to know what it has not asked for yet, so the unpaged facts do not shrink with the page."""
        everything = long_history.history()
        page = long_history.history(limit=2, offset=3)

        assert page["total"] == everything["total"] == len(everything["commits"]) == SNAPSHOTS
        assert page["retained"] == everything["retained"] == SNAPSHOTS
        assert page["ancestry"] == everything["ancestry"]
        assert page["reachable"] == everything["reachable"]
        assert len(page["ancestry"]) == SNAPSHOTS

    def test_offset_pages_through_the_order_the_unwindowed_call_returns(
        self, long_history: BrainService, audited: dict[str, list[str]]
    ) -> None:
        everything = long_history.history()
        reset(audited)

        commits: list[dict[str, Any]] = []
        snapshots: list[dict[str, Any]] = []
        for offset in range(0, SNAPSHOTS, 3):
            page = long_history.history(limit=3, offset=offset)
            assert len(page["commits"]) == min(3, SNAPSHOTS - offset)
            commits.extend(page["commits"])
            snapshots.extend(page["snapshots"])

        assert commits == everything["commits"]
        assert snapshots == everything["snapshots"]
        # Three pages, and between them every snapshot was audited exactly once: no page paid for another's rows.
        for step in AUDIT_STEPS:
            assert sorted(audited[step]) == sorted(digests(everything["commits"])), step

    def test_an_offset_without_a_limit_returns_the_rest(
        self, long_history: BrainService, audited: dict[str, list[str]]
    ) -> None:
        everything = long_history.history()
        reset(audited)

        rest = long_history.history(offset=SNAPSHOTS - 2)

        assert rest["commits"] == everything["commits"][-2:]
        assert len(audited["integrity"]) == 2

    def test_a_window_past_the_end_is_empty_and_audits_nothing(
        self, long_history: BrainService, audited: dict[str, list[str]]
    ) -> None:
        page = long_history.history(limit=3, offset=SNAPSHOTS)

        assert page["commits"] == []
        assert page["snapshots"] == []
        assert page["total"] == SNAPSHOTS
        assert page["retained"] == SNAPSHOTS
        assert audited == {step: [] for step in AUDIT_STEPS}

    @pytest.mark.parametrize("window", [{"offset": -1}, {"limit": -1}, {"limit": 3, "offset": -3}])
    def test_a_window_before_zero_is_a_usage_error(self, long_history: BrainService, window: dict[str, int]) -> None:
        """A negative bound would slice from the wrong end and return rows nobody asked for, quietly."""
        with pytest.raises(UsageError):
            long_history.history(limit=window.get("limit"), offset=window.get("offset", 0))


class TestRetainedRowsOutsideTheCommitWindow:
    """``snapshots`` follows the SDK's retained order and ``commits`` the audit order, and the two can disagree."""

    @pytest.fixture
    def reordered(self, long_history: BrainService, monkeypatch: pytest.MonkeyPatch) -> BrainService:
        """The retained list oldest first, the way it disagrees with HEAD-first after a rollback, only more so."""
        original = Brain.history
        monkeypatch.setattr(Brain, "history", lambda brain: list(reversed(original(brain))))
        return long_history

    def test_a_retained_snapshot_outside_the_commit_window_is_still_a_whole_row(
        self, reordered: BrainService, audited: dict[str, list[str]]
    ) -> None:
        everything = reordered.history()
        rows = {str(row["digest"]): row for row in everything["commits"]}
        assert digests(everything["snapshots"]) == list(reversed(digests(everything["commits"])))
        reset(audited)

        page = reordered.history(limit=2)

        assert page["commits"] == everything["commits"][:2]
        assert page["snapshots"] == everything["snapshots"][:2]
        assert not set(digests(page["snapshots"])) & set(digests(page["commits"]))
        assert page["snapshots"] == [rows[digest] for digest in digests(page["snapshots"])]
        # Four rows returned, four snapshots audited: the bound is the answer's size, not the history's.
        for step in AUDIT_STEPS:
            assert sorted(audited[step]) == sorted(digests(page["commits"]) + digests(page["snapshots"])), step

    def test_a_snapshot_in_both_lists_is_audited_once(
        self, reordered: BrainService, audited: dict[str, list[str]]
    ) -> None:
        page = reordered.history(limit=SNAPSHOTS)

        assert sorted(digests(page["snapshots"])) == sorted(digests(page["commits"]))
        for step in AUDIT_STEPS:
            assert Counter(audited[step]) == Counter(digests(page["commits"])), step


class TestUnreadableSnapshots:
    def test_unresolved_digests_close_the_list_and_a_window_reaches_them(
        self, long_history: BrainService, audited: dict[str, list[str]]
    ) -> None:
        """A pruned ancestor is still part of the history; it is the last row, and costs nothing to report."""
        brain = long_history.brain()
        lost = brain.ancestry()[3]
        blob(brain, lost).unlink()
        reopened = BrainService(long_history.config)

        everything = reopened.history()
        assert everything["commits"][-1]["digest"] == str(lost)
        assert everything["commits"][-1]["resolvable"] is False
        # The unreadable document is a row a pager can reach, so it is counted; it is not a retained snapshot.
        assert everything["total"] == len(everything["commits"]) == SNAPSHOTS
        assert everything["retained"] == SNAPSHOTS - 1
        assert all(row["resolvable"] for row in everything["commits"][:-1])
        reset(audited)

        tail = reopened.history(limit=2, offset=len(everything["commits"]) - 2)

        assert tail["commits"] == everything["commits"][-2:]
        assert tail["total"] == everything["total"]
        assert [row["resolvable"] for row in tail["commits"]] == [True, False]
        assert audited["integrity"] == digests(tail["commits"][:1])


class TestSharedIntegrity:
    """One audit hashes a block once, and still answers what ``Brain.verify()`` answers at every snapshot."""

    @staticmethod
    def sdk(brain: Brain, snapshot: Snapshot) -> bool | type[Exception]:
        historical = Brain(
            brain.store, actor=brain.actor, snapshot=snapshot, assisted_by=brain.assisted_by, policy=brain.policy
        )
        try:
            return historical.verify()
        except Exception as error:
            return type(error)

    @staticmethod
    def ours(audit: AuthorshipAudit, snapshot: Snapshot) -> bool | type[Exception]:
        try:
            return audit.integrity(snapshot)
        except Exception as error:
            return type(error)

    @staticmethod
    def chain(brain: Brain) -> list[Snapshot]:
        """Every snapshot of the first-parent chain, oldest first."""
        return [Snapshot.from_document(brain.store.get_bytes(digest)) for digest in reversed(brain.ancestry())]

    def test_a_block_is_hashed_once_however_many_snapshots_contain_it(
        self, long_history: BrainService, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        brain = long_history.brain()
        audit = AuthorshipAudit(brain, policy=long_history.config.project.authenticity.build())
        snapshots = self.chain(brain)
        store = type(brain.store)
        original = store.get_block
        decoded: Counter[BlockId] = Counter()

        def counting(self: Any, block_id: BlockId) -> Any:
            decoded[block_id] += 1
            return original(self, block_id)

        monkeypatch.setattr(store, "get_block", counting)

        assert all(audit.integrity(snapshot) is True for snapshot in snapshots)

        held = {block for module in brain.modules().values() for block in module.composition}
        assert set(decoded) == held
        assert set(decoded.values()) == {1}
        # The SDK's own loop, for scale: every block again at every snapshot that has it.
        decoded.clear()
        assert all(self.sdk(brain, snapshot) is True for snapshot in snapshots)
        assert sum(decoded.values()) > len(held) * 2

    @staticmethod
    def blocks(brain: Brain, snapshot: Snapshot) -> set[BlockId]:
        historical = Brain(brain.store, actor=brain.actor, snapshot=snapshot, policy=brain.policy)
        return {block for module in historical.modules().values() for block in module.composition}

    @pytest.mark.parametrize("newest_first", [False, True])
    def test_a_block_that_does_not_hash_to_its_identity_fails_exactly_the_snapshots_the_sdk_fails(
        self, long_history: BrainService, newest_first: bool
    ) -> None:
        """Remembering a verdict must not launder it: the bad block fails every snapshot that commits to it, and
        whichever snapshot meets it first, the ones that never held it still pass."""
        brain = long_history.brain()
        snapshots = self.chain(brain)
        victim = sorted(self.blocks(brain, snapshots[4]) - self.blocks(brain, snapshots[3]), key=str)[0]
        donor = sorted(self.blocks(brain, snapshots[0]), key=str)[0]
        # Canonical bytes of a different block, filed under the victim's identity: they decode, and they hash to
        # something else, which is the failure `verify` exists to catch.
        blob(brain, victim).write_bytes(brain.store.get_bytes(donor))

        expected = [self.sdk(brain, snapshot) for snapshot in snapshots]
        assert expected[:4] == [True] * 4
        assert True not in expected[4:]

        audit = AuthorshipAudit(brain, policy=long_history.config.project.authenticity.build())
        order = list(reversed(range(SNAPSHOTS))) if newest_first else list(range(SNAPSHOTS))
        answers = {position: self.ours(audit, snapshots[position]) for position in order}
        assert [answers[position] for position in range(SNAPSHOTS)] == expected

    def test_history_reports_the_failure_on_every_row_that_commits_to_the_block(
        self, long_history: BrainService
    ) -> None:
        brain = long_history.brain()
        snapshots = self.chain(brain)
        victim = sorted(self.blocks(brain, snapshots[4]) - self.blocks(brain, snapshots[3]), key=str)[0]
        donor = sorted(self.blocks(brain, snapshots[0]), key=str)[0]
        blob(brain, victim).write_bytes(brain.store.get_bytes(donor))
        expected = {str(snapshot.digest): self.sdk(brain, snapshot) for snapshot in snapshots}

        rows = BrainService(long_history.config).history()["commits"]

        assert {row["digest"]: row["integrity"] for row in rows} == {
            digest: answer if isinstance(answer, bool) else None for digest, answer in expected.items()
        }
        assert [row["integrity"] for row in rows].count(True) == 4

    def test_a_redacted_block_is_excused_exactly_where_the_sdk_excuses_it(self, tmp_path: Path) -> None:
        """A tombstone changes which blocks a version answers for, so it is part of what names a version."""
        config_file = tmp_path / "vitruvio.toml"
        config_file.write_text(
            '[brain]\npath = "./brain"\n\n[actor]\nid = "tester@example.com"\n\n'
            '[policy]\nprofile = "conservative"\nredactable_media_types = ["text/markdown"]\n',
            encoding="utf-8",
        )
        BrainService(resolve(brain=tmp_path / "brain", config=config_file, require_layout=False)).init()
        service = BrainService(resolve(brain=tmp_path / "brain", config=config_file, assisted_by=[]))
        registered = []
        for number in range(3):
            source = tmp_path / f"fixture-{number}.md"
            source.write_text(f"# Fixture {number}\n\nID-{number}.\n", encoding="utf-8")
            registered.append(str(service.register(Evidence.from_path(source, media_type="text/markdown"))["block_id"]))
        service.redact(registered[0], memory_type="canonical", reason="personal data")

        brain = BrainService(service.config).brain()
        snapshots = self.chain(brain)
        assert any(reference.tombstones for reference in snapshots[-1].modules.values())
        assert not any(reference.tombstones for reference in snapshots[0].modules.values())

        audit = AuthorshipAudit(brain, policy=service.config.project.authenticity.build())
        expected = [self.sdk(brain, snapshot) for snapshot in snapshots]
        assert [self.ours(audit, snapshot) for snapshot in snapshots] == expected
        assert expected == [True] * len(snapshots)


def test_zero_limit_returns_counts_without_rows(long_history: BrainService) -> None:
    empty = long_history.history(limit=0)
    assert empty["total"] == SNAPSHOTS
    assert empty["commits"] == empty["snapshots"] == []
    page = long_history.history(limit=2, offset=1, include_snapshots=False)
    assert page["snapshots"] == []
    assert page["commits"] == long_history.history()["commits"][1:3]


def test_equal_timestamps_do_not_repeat_or_drop_commits(service: BrainService, monkeypatch: pytest.MonkeyPatch) -> None:
    fixed = utc_timestamp(datetime.now(UTC))
    monkeypatch.setattr(snapshot_module, "utc_timestamp", lambda: fixed)
    for index in range(4):
        service.register(Evidence.from_bytes(str(index).encode(), origin=f"fixture:{index}", media_type="text/plain"))
    rows = service.history()["commits"]
    pages = [service.history(limit=1, offset=i, include_snapshots=False)["commits"][0] for i in range(len(rows))]
    assert digests(pages) == digests(rows)
    assert len(set(digests(pages))) == 4
    assert pages[0]["head"]
