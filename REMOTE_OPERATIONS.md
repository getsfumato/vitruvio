# Hosted query inventory

Only the four named endpoints are enabled. Protocol eligibility alone grants no permission.
The independent Empireo MCP allowlist stays at twelve tools. No generic dispatch is supported.
Capabilities use 0 for inspect, 1 for browse, 2 for retrieve, 3 for write and None for no session.

| Operation | Remote | Mutates | Capability | Result | Disposition |
|---|---|---|---|---|---|
| LifecycleOps.init | exposed | True | 0 | json | Excluded — requires write authorization |
| LifecycleOps.state | exposed | False | 0 | typed | /v1/brain/state |
| LifecycleOps.verify | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| LifecycleOps.history | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| LifecycleOps.info | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| InspectionOps.resolvability | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| InspectionOps.resolve | exposed | False | 0 | json | /v1/blocks/resolve |
| InspectionOps.prove | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| InspectionOps.module | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| InspectionOps.roots | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| BrowsingOps.blocks | exposed | False | 1 | typed | Structural — use SDK inspection in Empireo, stream binary separately |
| BrowsingOps.content | exposed | False | 0 | binary | Structural — use SDK inspection in Empireo, stream binary separately |
| BrowsingOps.content_range | exposed | False | 0 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| BrowsingOps.export_content | local | True | 0 | json | Local only — host resources |
| BrowsingOps.related | exposed | False | 1 | json | Structural — use SDK inspection in Empireo, stream binary separately |
| CatalogOps.catalog_show | exposed | False | 0 | json | Deferred read — needs a scoped response and resource limits |
| CatalogOps.catalog_tree | exposed | False | 1 | json | Deferred read — needs a scoped response and resource limits |
| CatalogOps.catalog_apply | exposed | True | 3 | json | Excluded — requires write authorization |
| CatalogOps.catalog_browse | exposed | False | 1 | json | Deferred read — needs a scoped response and resource limits |
| CatalogOps.catalog_path | exposed | False | 1 | json | Deferred read — needs a scoped response and resource limits |
| AuthenticityOps.auth_keys | exposed | False | None | json | Administrative — deployment or trust policy |
| AuthenticityOps.auth_status | exposed | False | 0 | json | Administrative — deployment or trust policy |
| AuthenticityOps.auth_trust_root | exposed | False | 0 | json | Administrative — deployment or trust policy |
| AuthenticityOps.auth_sign | exposed | True | 0 | json | Excluded — requires write authorization |
| AuthenticityOps.auth_pin | exposed | True | 0 | json | Excluded — requires write authorization |
| AuthenticityOps.auth_attribution | exposed | False | 0 | json | Administrative — deployment or trust policy |
| AuthenticityOps.auth_plan_rotation | exposed | False | 0 | json | Administrative — deployment or trust policy |
| AuthenticityOps.auth_countersign | exposed | True | 0 | json | Excluded — requires write authorization |
| AuthenticityOps.auth_rotate | exposed | True | 3 | json | Excluded — requires write authorization |
| AuthenticityOps.auth_revoke | exposed | True | 3 | json | Excluded — requires write authorization |
| MigrationOps.plan_migration | local | False | 0 | json | Local only — host resources |
| MigrationOps.migrate | local | True | 3 | json | Local only — host resources |
| RegistrationOps.register | exposed | True | 3 | json | Excluded — requires write authorization |
| RegistrationOps.replace | exposed | True | 3 | json | Excluded — requires write authorization |
| RegistrationOps.put_content | exposed | True | 3 | json | Excluded — requires write authorization |
| TaskOps.define_task | exposed | False | 2 | json | Deferred read — needs a scoped response and resource limits |
| TaskOps.task_schema | exposed | False | 2 | json | Deferred read — needs a scoped response and resource limits |
| TaskOps.validate_candidates | exposed | True | 3 | json | Excluded — requires write authorization |
| TaskOps.commit_candidates | exposed | True | 3 | json | Excluded — requires write authorization |
| TaskOps.commit_rendition | local | True | 3 | json | Local only — host resources |
| TaskOps.ingest_run | exposed | True | 3 | json | Excluded — requires write authorization |
| TaskOps.pipelines | exposed | False | None | json | Deferred read — needs a scoped response and resource limits |
| SourceOps.sources | exposed | False | None | json | Deferred read — needs a scoped response and resource limits |
| SourceOps.source_kinds | exposed | False | None | json | Deferred read — needs a scoped response and resource limits |
| SourceOps.scaffold_source | local | True | None | json | Local only — host resources |
| SourceOps.add_source | local | True | None | json | Local only — host resources |
| SourceOps.remove_source | exposed | True | None | json | Excluded — requires write authorization |
| SourceOps.pull_source | exposed | True | 3 | json | Excluded — requires write authorization |
| SourceOps.pull_all | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.plan_drop | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.drop | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.drop_by_producer | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.supersede | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.demote | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.prune | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.redact | exposed | True | 3 | json | Excluded — requires write authorization |
| RetentionOps.policy | exposed | False | None | json | Deferred read — needs a scoped response and resource limits |
| IndexOps.index_list | exposed | False | 0 | json | Deferred read — needs a scoped response and resource limits |
| IndexOps.index_build | exposed | True | 3 | json | Excluded — requires write authorization |
| IndexOps.index_stats | exposed | False | 0 | json | Deferred read — needs a scoped response and resource limits |
| IndexOps.index_verify | exposed | False | 0 | json | Deferred read — needs a scoped response and resource limits |
| IndexOps.index_gc | exposed | True | None | json | Excluded — requires write authorization |
| BenchmarkOps.bench | local | False | 2 | json | Local only — host resources |
| EmbedderOps.embedders | exposed | False | None | json | Administrative — deployment or trust policy |
| EmbedderOps.test_embedder | exposed | False | None | json | Administrative — deployment or trust policy |
| EmbedderOps.use_embedder | local | True | None | json | Local only — host resources |
| DiagnosisOps.doctor | exposed | False | 0 | json | Administrative — deployment or trust policy |
| ProjectOps.project | exposed | False | None | json | Deferred read — needs a scoped response and resource limits |
| ProjectOps.add_brain | local | True | 0 | json | Local only — host resources |
| ProjectOps.remove_brain | exposed | True | None | json | Excluded — requires write authorization |
| RemoteOps.reference_for | exposed | False | None | scalar | Deferred read — needs a scoped response and resource limits |
| PublishOps.pack | exposed | True | 3 | json | Excluded — requires write authorization |
| PublishOps.registry_check | exposed | False | 0 | json | Administrative — deployment or trust policy |
| PublishOps.push | exposed | True | 3 | json | Excluded — requires write authorization |
| PublishOps.push_all | exposed | True | 3 | json | Excluded — requires write authorization |
| PublishOps.tags | exposed | False | None | json | Deferred read — needs a scoped response and resource limits |
| InstallOps.plan_pull | exposed | False | 0 | json | Deferred read — needs a scoped response and resource limits |
| InstallOps.pull | exposed | True | 3 | json | Excluded — requires write authorization |
| InstallOps.fetch | exposed | True | 3 | json | Excluded — requires write authorization |
| BranchOps.branch_current | exposed | False | None | scalar | Deferred read — needs a scoped response and resource limits |
| BranchOps.branch_list | exposed | False | 0 | json | Deferred read — needs a scoped response and resource limits |
| BranchOps.branch_create | exposed | True | 3 | json | Excluded — requires write authorization |
| BranchOps.branch_switch | exposed | True | 3 | json | Excluded — requires write authorization |
| BranchOps.branch_delete | exposed | True | 3 | json | Excluded — requires write authorization |
| BranchOps.branch_merge | exposed | True | 3 | json | Excluded — requires write authorization |
| ReconcileOps.declared_strategy | exposed | False | None | scalar | Deferred read — needs a scoped response and resource limits |
| ReconcileOps.contains | exposed | False | 0 | scalar | Deferred read — needs a scoped response and resource limits |
| ReconcileOps.plan | exposed | False | 0 | typed | Deferred read — needs a scoped response and resource limits |
| ReconcileOps.reconcile | exposed | True | 3 | typed | Excluded — requires write authorization |
| ReconcileOps.status | exposed | False | 0 | typed | Deferred read — needs a scoped response and resource limits |
| ReconcileOps.resolve | exposed | True | 3 | typed | Excluded — requires write authorization |
| ReconcileOps.accept_removals | exposed | True | 3 | typed | Excluded — requires write authorization |
| ReconcileOps.continue_ | exposed | True | 3 | typed | Excluded — requires write authorization |
| ReconcileOps.abort | exposed | True | 3 | typed | Excluded — requires write authorization |
| ReconcileOps.tree | exposed | False | 0 | json | Deferred read — needs a scoped response and resource limits |
| RetrievalOps.search | exposed | False | 2 | typed | /v1/search |
| RetrievalOps.explain | exposed | False | 2 | typed | /v1/explain |
| SqlOps.sql | exposed | False | 2 | typed | Deferred read — needs a scoped response and resource limits |
| SqlOps.sql_explain | exposed | False | 2 | typed | Deferred read — needs a scoped response and resource limits |
| SqlOps.sql_schema | exposed | False | None | typed | Deferred read — needs a scoped response and resource limits |
| CompoundOps.compound_search | exposed | False | 2 | typed | Deferred read — needs a scoped response and resource limits |
| CompoundOps.compound_explain | exposed | False | 2 | typed | Deferred read — needs a scoped response and resource limits |
| CompoundOps.compound_sql | exposed | False | 2 | typed | Deferred read — needs a scoped response and resource limits |
| CompoundOps.compound_sql_explain | exposed | False | 2 | typed | Deferred read — needs a scoped response and resource limits |
