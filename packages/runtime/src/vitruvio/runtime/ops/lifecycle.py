"""Creating a brain, and reading what it currently is.

Every operation opens at ``INSPECT`` -- or, for `init`, creates -- and none registers an index. That is the whole
reason the capability exists: `state` reads a pointer file, and standing up a vector index to do it would import
an embedder.

`init` calls ``open_brain`` directly, with ``create=True``: a session hands out brains that already exist.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any, cast

from vitruvio.kernel import Origin, ResolvedConfig, UsageError, VitruvioError
from vitruvio.runtime import wire
from vitruvio.runtime.assembly import Capability, open_brain
from vitruvio.runtime.lifecycle_result import StateResult
from vitruvio.runtime.mapping import translated
from vitruvio.runtime.session import BrainSession


class LifecycleOps:
    """The brain's lifecycle, as operations."""

    def __init__(self, session: BrainSession) -> None:
        """
        Args:
            session (BrainSession): The shared session.
        """
        self.session = session

    @property
    def config(self) -> ResolvedConfig:
        """The resolved configuration, read through the session that owns it."""
        return self.session.config

    def init(  # noqa: PLR0912
        self,
        *,
        force: bool = False,
        governed: bool = False,
        trust_root: Mapping[str, Any] | None = None,
        sign_with: Sequence[str] = (),
        govern_quorum: int = 1,
        labels: Mapping[str, str] | None = None,
        write_config: bool = True,
    ) -> dict[str, Any]:
        """
        Create a brain, and a ``vitruvio.toml`` beside it.

        Writing the configuration file is the part that makes the brain reproducible: it records the actor, the
        policy and the embedder, so a second clone retrieves comparably rather than by coincidence.

        Args:
            force (bool): Overwrite an existing ``vitruvio.toml``. The layout itself is never overwritten --
                ``Brain`` opening an existing layout is a normal open, not a clobber.
            governed (bool): Create a genesis carrying a trust root.
            trust_root (Mapping[str, Any] | None): Explicit trust-root document. Implies ``governed``.
            sign_with (Sequence[str]): SSH-agent fingerprints that explicitly sign the genesis.
            govern_quorum (int): Quorum for a trust root synthesized from ``sign_with``.
            labels (Mapping[str, str] | None): Optional genesis annotations used by migration.
            write_config (bool): Whether to write the neighbouring project file.

        Returns:
            dict[str, Any]: The brain path, the configuration written, and the empty snapshot's digest.

        Raises:
            VitruvioError: If the path exists and holds something that is not a brain.
        """
        from vitruvio.kernel import CONFIG_FILE, is_layout, update_config

        path = self.config.brain
        existed = is_layout(path)
        if path.exists() and not path.is_dir():
            raise VitruvioError(f"{path} is a file, not a directory", hint="choose a path for the brain directory")
        if path.exists() and any(path.iterdir()) and not existed:
            raise VitruvioError(
                f"{path} is not empty and is not a brain",
                hint="choose an empty directory, or an existing brain",
            )

        if existed and (governed or trust_root is not None):
            raise VitruvioError(
                f"{path} already has a genesis, so governance cannot be asserted retroactively",
                hint="create a new governed brain and run `vitruvio brain migrate`",
            )

        if sign_with and not (governed or trust_root is not None):
            raise UsageError(
                "--sign-with cannot sign an ungoverned genesis",
                hint="pass --governed (or --trust-root), or omit --sign-with",
            )

        if governed or trust_root is not None:
            from boltzmann.authenticity import AgentSigner, Scope, TrustedKey, TrustRoot
            from boltzmann.brain import Brain

            from vitruvio.runtime.assembly import _planner, build_indices

            with translated():
                signers = [AgentSigner(key) for key in sign_with]
                if trust_root is not None:
                    root = TrustRoot.model_validate(trust_root)
                else:
                    if not signers:
                        raise VitruvioError(
                            "a governed genesis needs a trust-root document or at least one --sign-with key",
                            hint="run `vitruvio auth keys`, then repeat brain init with --sign-with SHA256:...",
                        )
                    root = TrustRoot(
                        revision=1,
                        govern_quorum=govern_quorum,
                        keys=tuple(
                            TrustedKey(
                                key=signer.public_key,
                                subject=self.config.actor().id,
                                scopes=tuple(Scope),
                                since=1,
                            )
                            for signer in signers
                        ),
                    )
                brain = Brain.init(
                    path,
                    actor=self.config.actor(),
                    assisted_by=self.config.collaborators(),
                    trust_root=root,
                    signers=signers,
                    labels=dict(labels or {}),
                    policy=self.config.policy(),
                    planner=_planner(self.config, Capability.INSPECT),
                    indices=build_indices(self.config, Capability.INSPECT),
                )
        else:
            with translated():
                brain = open_brain(self.config, Capability.INSPECT, create=True)
                if labels and not existed:
                    from boltzmann.module.snapshot import Snapshot

                    # pyboltzmann 0.9 only exposes genesis labels on governed Brain.init.
                    # Preserve migration attribution for an ungoverned genesis through the
                    # same snapshot-advance primitive that Brain.init itself uses.
                    brain._advance(Snapshot(labels=dict(labels)))

        config_path = (self.config.config_file or path.parent / CONFIG_FILE).resolve()
        wrote_config = False
        if write_config and (force or not config_path.exists()):
            try:
                relative = path.resolve().relative_to(config_path.parent)
                declared = f"./{relative}"
            except ValueError:
                # The brain is not under the configuration file's directory. An absolute path is correct here,
                # and honest: this project is not self-contained.
                declared = str(path.resolve())
            update_config(config_path, "brain.path", declared)
            if self.config.project.actor.id:
                update_config(config_path, "actor.id", self.config.project.actor.id)
                update_config(config_path, "actor.kind", self.config.project.actor.kind.value)
            if self.config.collaborators_origin is Origin.FLAG and self.config.project.assisted_by:
                # Only what the flag named. Parties inherited from an enclosing project's declaration are that
                # project's to keep in one place, not to copy under every brain it creates.
                update_config(
                    config_path,
                    "brain.assisted_by",
                    [spec.model_dump(mode="json", exclude_none=True) for spec in self.config.project.assisted_by],
                )
            update_config(config_path, "policy.profile", self.config.project.policy.profile.value)
            wrote_config = True

        snapshot = brain.snapshot()
        snapshot_root = snapshot.trust_root
        return {
            "brain": str(path),
            "created": not existed,
            "config_file": str(config_path) if wrote_config else None,
            "snapshot": wire.snapshot(snapshot),
            "governed": snapshot_root is not None,
            "trust_root": str(snapshot_root.digest) if snapshot_root is not None else None,
            "signatures": len(brain.signatures()),
        }

    def state(self) -> StateResult:
        """
        The brain's head pointer, snapshot and installed modules.

        Returns:
            StateResult: Enough to answer "what is installed, at which version, pulled from where".
        """
        brain = self.session.brain(Capability.INSPECT)
        with translated():
            snapshot = brain.snapshot()
            return cast(
                StateResult,
                {
                    "brain": str(self.config.brain),
                    "brain_origin": self.config.brain_origin.value,
                    "state": brain.state(),
                    "snapshot": wire.snapshot(snapshot),
                    "installed": [kind.value for kind in snapshot.installed],
                    "block_count": snapshot.block_count,
                    "origin": brain.origin.model_dump(mode="json") if brain.origin else None,
                    "ancestry": [str(digest) for digest in brain.ancestry()],
                    "actor": self.config.project.actor.model_dump(mode="json"),
                },
            )

    def verify(self) -> dict[str, Any]:
        """
        Recompute every module's Merkle root from its blocks and compare.

        Returns:
            dict[str, Any]: Whether the brain verifies, and each module's root.
        """
        brain = self.session.brain(Capability.INSPECT)
        with translated():
            snapshot = brain.snapshot()
            return {
                "verified": brain.verify(),
                "roots": {kind.value: str(snapshot.root_of(kind)) for kind in snapshot.installed},
                "block_count": snapshot.block_count,
            }

    def history(self, *, limit: int | None = None, offset: int = 0, include_snapshots: bool = True) -> dict[str, Any]:
        """
        The retained SDK history and the reachable audit log, audited one window at a time.

        Ordering the snapshots is cheap and auditing one is not: a row is an authentication against the trust root
        in force at its position plus a Merkle check of the brain as it stood there. So the order is settled over
        every snapshot first and only the rows this call returns are audited, which is what makes ``limit`` a bound
        on the work and not only on the answer. ``total``, ``retained``, ``ancestry`` and ``reachable`` always
        describe the whole history, so a caller paging through it knows what it has not asked for yet.

        Args:
            limit (int | None): How many rows to return. ``None`` returns every row from ``offset`` on.
            offset (int): How many rows to skip, counted in the order returned.
            include_snapshots (bool): Audit the retained window too. Otherwise return an empty snapshots array.

        Returns:
            dict[str, Any]: ``commits`` is the audit view -- reachable merge parents and discarded retained
            snapshots included, HEAD first, unreadable snapshot documents last. ``snapshots`` is the same window
            over the SDK's retained order, kept for compatibility. The two orders can disagree, after a rollback
            for one, so a retained snapshot is audited for ``snapshots`` even when ``commits`` leaves it outside
            the window; a snapshot in both is audited once. ``total`` counts every row ``commits`` can page over,
            as ``retained`` does for ``snapshots``: neither depends on the window, and ``total`` is not derivable
            from ``reachable``, because a retained snapshot a rollback left behind is a row without being reachable.

        Raises:
            UsageError: The window starts before zero, or holds fewer than zero rows.
        """
        if offset < 0 or (limit is not None and limit < 0):
            raise UsageError("a history window cannot start before zero or hold fewer than zero rows")
        end = offset + limit if limit is not None else None
        brain = self.session.brain(Capability.INSPECT)
        with translated():
            from boltzmann.module.snapshot import Snapshot

            from vitruvio.runtime.authorship import AuthorshipAudit

            audit = AuthorshipAudit(brain, policy=self.config.project.authenticity.build())
            retained_snapshots = list(brain.history())
            resolved = list(audit.snapshots().values())
            head = str(brain.snapshot().digest)
            resolved.sort(
                key=lambda item: (str(item.digest) == head, str(item.created_at), str(item.digest)), reverse=True
            )
            # The two answer different questions and a reader needs both to make sense of the list. `ancestry` is
            # the first-parent chain -- what the protocol reads as *what this brain is*, and what an audit walks.
            # `reachable` is containment across every parent, which is what a fast-forward check asks: a merged-in
            # history is genuinely in here without appearing on the chain. Reported rather than derived, because
            # being *a* parent of something retained does not put a snapshot on either.
            chain = [str(digest) for digest in brain.ancestry()]
            on_chain = frozenset(chain)
            reachable = sorted(str(digest) for digest in brain.reachable_history())
            audited: dict[str, dict[str, Any]] = {}

            def row(snapshot: Snapshot) -> dict[str, Any]:
                digest = str(snapshot.digest)
                if digest in audited:
                    return audited[digest]
                participants = audit.participants(snapshot)
                try:
                    authentication = audit.authenticate(snapshot)
                except Exception as error:
                    authentication = {
                        "state": "unknown",
                        "pinned": False,
                        "trust_root": str(snapshot.trust_root.digest) if snapshot.trust_root else None,
                        "attribution": {"evidence_gaps": [str(error)]},
                    }
                try:
                    integrity = audit.integrity(snapshot)
                except Exception:
                    integrity = None
                audited[digest] = {
                    **wire.snapshot(snapshot),
                    **participants,
                    "head": digest == head,
                    "on_ancestry": digest in on_chain,
                    "resolvable": True,
                    "integrity": integrity,
                    "authenticity": authentication.get("state", "unknown"),
                    "authorized": authentication.get("state") == "authorized",
                    "pinned": bool(authentication.get("pinned")),
                    "attribution": authentication.get("attribution"),
                }
                return audited[digest]

            def unresolved(digest: str) -> dict[str, Any]:
                return {
                    "digest": digest,
                    "resolvable": False,
                    "head": digest == head,
                    "on_ancestry": digest in on_chain,
                    "integrity": None,
                    "authenticity": "unknown",
                    "authorized": False,
                    "pinned": False,
                    "actors": [],
                    "assisted_by": [],
                    "complete": False,
                    "evidence_gaps": ["snapshot document is not resolvable"],
                }

            # Sliced before anything is audited. Unreadable documents close the list, so a window that runs past
            # the resolved rows reaches them without a second offset.
            ordered: list[Snapshot | str] = [*resolved, *audit.unresolved_history()]
            commits = [
                row(entry) if isinstance(entry, Snapshot) else unresolved(entry) for entry in ordered[offset:end]
            ]
            snapshots = [row(snapshot) for snapshot in retained_snapshots[offset:end]] if include_snapshots else []
        return {
            "snapshots": snapshots,
            "commits": commits,
            "total": len(ordered),
            "retained": len(retained_snapshots),
            "ancestry": chain,
            "reachable": reachable,
        }

    def info(self) -> dict[str, Any]:
        """
        Per-module shape: roots, block counts, and which indices are registered.

        Returns:
            dict[str, Any]: The brain's anatomy.
        """
        brain = self.session.brain(Capability.INSPECT)
        with translated():
            modules = brain.modules()
            return {
                "brain": str(self.config.brain),
                "modules": [wire.module(module) for module in modules.values()],
                # Read from disk rather than from `brain.travelling_indices`. At INSPECT capability no index is
                # registered -- deliberately, so this command never constructs an embedder -- so the brain's own answer
                # would be an honest "none about this session" and a misleading answer to the question actually being
                # asked, which is whether a publish would carry a vector index.
                "travelling_indices": self._travelling_on_disk(),
                "policy": self.config.policy().model_dump(mode="json"),
            }

    def _travelling_on_disk(self) -> list[str]:
        """
        Which modules have a vector index persisted.

        Delegated to :func:`vitruvio.runtime.indexset.travelling_on_disk`, which owns where the sidecars live.
        Reading the directory here as well is how the same path came to be written in six places.

        Returns:
            list[str]: Memory types with a non-empty vector index on disk.
        """
        from vitruvio.runtime.indexset import travelling_on_disk

        return travelling_on_disk(self.config)
