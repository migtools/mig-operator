"""Guard the controls that stop a MigrationController spec from driving operator internals.

ansible-operator passes every key of the CR spec to the role as an Ansible
extra-var. Extra-vars are the highest-precedence variable source in Ansible --
they outrank role defaults/, role vars/ and set_fact, and they do so under any
variable name, so the role cannot defend itself by recomputing or renaming a
value. The controls therefore live in watches.yaml and in the CRD schema, and
this module is what keeps them in place.

Tenants reach MigrationController through the aggregated edit/admin
ClusterRoles OLMv0 generates for every owned CRD (CVE-2026-133354 /
RHSB-2026-022). Reconcile is currently confined to the operator's own namespace
by WATCH_NAMESPACE and an OwnNamespace-only CSV, but that is an install-mode
flag rather than an authorization check.
"""

from pathlib import Path
import re
import unittest

import yaml

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "roles/migrationcontroller"
BUNDLE = ROOT / "deploy/olm-catalog/bundle/manifests"
CSV = BUNDLE / "crane-operator.v99.0.0.clusterserviceversion.yaml"
QUICKVIEW = ROOT / "docs/usage/MigrationControllerConfigQuickView.md"

# Not part of the documented CR API, and each one is an escalation primitive:
# mig_namespace names the Namespace that gets PodSecurity enforce=privileged
# and the subject of the cluster-scoped rsync-anyuid SCC, the controller and
# log-reader images run under the near-cluster-admin migration-controller
# ServiceAccount, and the hook-runner image executes user-supplied playbooks.
PINNED = (
    "mig_namespace",
    "mig_controller_image_fqin",
    "mig_log_reader_image_fqin",
    "mig_ui_image_fqin",
    "hook_runner_image_fqin",
    "mtc_velero_plugin_fqin",
)


def watch():
    return yaml.safe_load((ROOT / "watches.yaml").read_text())[0]


def defaults():
    return yaml.safe_load((ROLE / "defaults/main.yml").read_text())


class WatchesTest(unittest.TestCase):
    def test_spec_values_are_not_templated(self):
        # Without markUnsafe a spec string is Jinja-rendered by the role, so a
        # value such as "{{ lookup('pipe', ...) }}" executes in the operator
        # pod, which holds the migration-operator ServiceAccount token.
        self.assertIs(watch().get("markUnsafe"), True)

    def test_namespace_follows_the_reconciled_cr(self):
        # ansible_operator_meta is written after the spec merge, so it is the
        # only namespace source a CR author cannot influence.
        self.assertEqual(
            (watch().get("vars") or {}).get("mig_namespace"),
            "{{ ansible_operator_meta.namespace }}",
        )

    def test_escalation_variables_are_pinned(self):
        pinned = watch().get("vars") or {}
        for name in PINNED:
            with self.subTest(variable=name):
                self.assertIn(
                    name,
                    pinned,
                    f"{name} is settable from the CR spec; pin it in watches.yaml vars:",
                )

    def test_new_images_are_pinned_or_documented(self):
        # Forces a decision on every image added later: either it is pinned
        # here, or it is part of the documented CR API in the quick view.
        documented = QUICKVIEW.read_text()
        pinned = watch().get("vars") or {}
        for name in sorted(k for k in defaults() if k.endswith("_fqin")):
            with self.subTest(variable=name):
                self.assertTrue(
                    name in pinned or name in documented,
                    f"{name} is neither pinned in watches.yaml nor documented as a CR setting",
                )


class RoleTest(unittest.TestCase):
    def test_role_asserts_its_namespace(self):
        tasks = yaml.safe_load((ROLE / "tasks/main.yml").read_text())
        self.assertTrue(
            any(
                "mig_namespace == ansible_operator_meta.namespace"
                in (task.get("ansible.builtin.assert") or task.get("assert") or {}).get("that", [])
                for task in tasks
            ),
            "tasks/main.yml must refuse to run outside the CR's namespace",
        )

    def test_no_template_reads_the_raw_cr_object(self):
        # makeParameters adds _<group>_<kind>[_spec] *after* markUnsafe has
        # run, so those objects carry tenant input with Jinja intact. On the
        # ansible-core versions this operator ships (2.15, 2.16) resolving a
        # variable templates its entire value, so naming even one key of the
        # raw object evaluates every sibling key -- remote code execution in
        # the operator pod. There is no safe read: use ordinary variables.
        for path in sorted((ROLE / "templates").glob("*.j2")):
            source = re.sub(r"\{#.*?#\}", "", path.read_text(), flags=re.S)
            with self.subTest(template=path.name):
                self.assertNotIn(
                    "_migration_openshift_io_migrationcontroller",
                    source,
                    "template reads the raw CR object, which markUnsafe does "
                    "not cover; read the ordinary variable instead",
                )

    def test_nested_keys_are_not_snake_cased(self):
        # Reading daemonset_node_selector as an ordinary variable is only
        # correct with the conversion off: MapToSnake recurses into nested
        # mapping keys and treats '-' as a separator, so the documented
        # node-role.kubernetes.io/worker selector would arrive renamed.
        self.assertIs(watch().get("snakeCaseParameters"), False)

    def test_conversion_is_a_no_op_for_every_role_variable(self):
        # snakeCaseParameters: false only stays safe while the role's own
        # variables are already snake_case; a camelCase default added later
        # would silently stop being settable from the CR.
        for name in defaults():
            with self.subTest(variable=name):
                self.assertEqual(
                    name,
                    name.lower(),
                    f"{name} is not snake_case; with snakeCaseParameters: false "
                    "it is no longer reachable from the CR spec",
                )

    def test_selector_keys_cannot_carry_jinja(self):
        # markUnsafe marks the values of a nested map but not its keys, so the
        # CRD is what keeps Jinja out of the keys.
        crd = yaml.safe_load(
            (BUNDLE / "migrationcontroller.crd.yaml").read_text())
        schema = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"][
            "properties"]["spec"]["properties"]["daemonset_node_selector"]
        self.assertEqual(schema["additionalProperties"]["pattern"], "^[^{}]*$")
        rules = " ".join(r["rule"] for r in schema["x-kubernetes-validations"])
        self.assertIn("!k.contains('{')", rules)
        self.assertIn("!k.contains('}')", rules)


class CRDTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        crd = yaml.safe_load((BUNDLE / "migrationcontroller.crd.yaml").read_text())
        cls.spec = crd["spec"]["versions"][0]["schema"]["openAPIV3Schema"]["properties"]["spec"]

    def test_pinned_variables_are_declared_and_rejected(self):
        # CEL cannot see fields hidden behind x-kubernetes-preserve-unknown-fields,
        # so each one has to be declared before a rule can reject it.
        rules = " ".join(rule["rule"] for rule in self.spec["x-kubernetes-validations"])
        collapsed = re.sub(r"\s+", "", rules)
        for name in PINNED:
            with self.subTest(variable=name):
                self.assertIn(name, self.spec["properties"])
                self.assertIn(f"!has(self.{name})", collapsed)

    def test_privilege_flags_are_booleans(self):
        for name in ("migration_rsync_privileged", "migration_rsync_super_privileged"):
            with self.subTest(variable=name):
                self.assertEqual(self.spec["properties"][name]["type"], "boolean")


class RBACTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        csv = yaml.safe_load(CSV.read_text())
        cls.cluster = {
            permission["serviceAccountName"]: permission["rules"]
            for permission in csv["spec"]["install"]["spec"]["clusterPermissions"]
        }

    def rules(self, account, group, resource):
        return [
            rule
            for rule in self.cluster[account]
            if group in rule.get("apiGroups", [])
            and (resource in rule.get("resources", []) or "*" in rule.get("resources", []))
        ]

    def test_scc_mutation_is_restricted_to_rsync_anyuid(self):
        # rsync-anyuid grants RunAsAny UID/GID and allowPrivilegeEscalation, and
        # it is the only SCC this operator manages.
        mutating = {"update", "patch", "delete", "*"}
        for rule in self.rules("migration-operator", "security.openshift.io",
                               "securitycontextconstraints"):
            if mutating & set(rule["verbs"]):
                with self.subTest(verbs=rule["verbs"]):
                    self.assertEqual(rule.get("resourceNames"), ["rsync-anyuid"])

    def test_no_bogus_verbs(self):
        # 'edit' is not a Kubernetes verb; it silently grants nothing.
        for account, rules in self.cluster.items():
            for rule in rules:
                with self.subTest(account=account, resources=rule.get("resources")):
                    self.assertNotIn("edit", rule["verbs"])

    def test_operator_cannot_delete_namespaces_cluster_wide(self):
        for rule in self.rules("migration-operator", "", "namespaces"):
            with self.subTest(verbs=rule["verbs"]):
                self.assertFalse({"delete", "deletecollection", "*"} & set(rule["verbs"]))


if __name__ == "__main__":
    unittest.main()
