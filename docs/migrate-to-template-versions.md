# Moving from VastTemplate to template versions

CI publishes private templates `<name>-v<version>` on Vast.ai. Manifests name them
with `templateRef: {name, version}`. The operator only reads templates.

Do the steps in this order. Do not run an older operator next to the new one.

1. **CRDs, then the operator** with `config.templateMode: preserve`. Existing
   VastTemplates and references without `version` keep working; nothing on
   Vast.ai is written. A new or changed VastTemplate is no longer registered.
2. **Check that the API server keeps the version**:
   `kubectl get vastinstance <name> -o jsonpath='{.spec.templateRef}'` after
   `kubectl apply --dry-run=server` of a manifest with `version`.
3. **Set `releasePolicy`**: `creatorIds`, one role per template name, and
   `accountEnv`. While a name in the account is not listed in `accountEnv`, no
   versioned template is launched. List the names that legacy roles still need.
4. **Publish** the versions with CI. Never rename an existing template.
5. **Change the references** to `name` and `version`, one resource at a time, with
   `updateStrategy.type: BlueGreen`. Keep the overrides as they are in this step.
   - Same template hash, image, command and env as the running rental: only the
     status changes, nothing is rented.
   - Anything else, such as a template with an old name: one blue-green
     replacement.
6. **Test a rollback**: set the previous version again.
7. **Remove the VastTemplates** when no VastInstance, group, unfinished operation
   or manual rental needs them. Flux would delete them while their finalizer
   holds, so annotate first:
   `kubectl annotate vasttemplate <name> vast.ai/templates-handed-over=true`,
   then remove them from Git. The templates stay on Vast.ai.

## Going back

Before step 5: install the previous chart version. **It writes and deletes
templates again**, so first add `kustomize.toolkit.fluxcd.io/prune: disabled` to the
VastTemplates and do not delete or edit any of them. After step 5 set the
references back to the VastTemplates first, while the new operator still runs.
Without `version` support the old operator would use a VastTemplate of the same
name.
