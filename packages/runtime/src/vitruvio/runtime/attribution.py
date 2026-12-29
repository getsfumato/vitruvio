"""Who an ingest is attributed to, and who assisted it."""

from __future__ import annotations

from vitruvio.kernel import (
    ActorNotDeclaredError,
    CollaboratorRequiredError,
    Origin,
    ResolvedConfig,
    load_project,
    select_config_file,
)


def require_attribution(config: ResolvedConfig) -> None:
    """
    Refuse an ingest whose attribution is assumed rather than stated.

    Ingest is where a model writes, so it is where the two attribution facts are checked: the actor is the one
    ``vitruvio.toml`` declares for this brain -- a flag or the environment cannot supply or replace it here --
    and the invocation says who assisted, by selecting among the declared parties or by saying nobody did.
    It reads only the configuration, so call it before any work: a refusal then costs nothing and commits nothing.

    Args:
        config (ResolvedConfig): The configuration of the brain that would be written.

    Raises:
        ActorNotDeclaredError: If the file declares no actor for this brain, or a layer above it named another.
        CollaboratorRequiredError: If the invocation did not say who assisted.
    """
    # The file as it is now, found the way a fresh invocation would find it: a service built before `init`
    # wrote the file carries no `config_file`, and the declaration it wrote is still the one that governs.
    source = config.config_file or select_config_file(brain=config.brain)
    declared_file = load_project(source) if source is not None else None
    declared = declared_file.declared_actor(config.brain_name).id if declared_file is not None else None
    if declared_file is None or not declared:
        raise ActorNotDeclaredError(
            "ingest attributes every block to the actor vitruvio.toml declares, and none is declared",
            hint="declare it once with `vitruvio config set actor.id you@example.com`; ingest does not take --actor",
        )
    if config.project.actor.id != declared:
        raise ActorNotDeclaredError(
            f"ingest attributes to the declared actor {declared!r}, not to {config.project.actor.id!r} named by a "
            "flag or the environment",
            hint="drop --actor and VITRUVIO_ACTOR_ID; if the declaration is wrong, change it in vitruvio.toml",
        )
    if config.collaborators_origin not in (Origin.FLAG, Origin.ENVIRONMENT):
        parties = ", ".join(spec.id for spec in declared_file.declared_collaborators(config.brain_name)) or "nobody"
        raise CollaboratorRequiredError(
            "ingest records who assisted it, and this invocation did not say",
            hint=(
                f"pass --assisted-by ID for each assisting agent (declared for this brain: {parties}), or "
                "--empty-assisted-by if nobody did"
            ),
        )
