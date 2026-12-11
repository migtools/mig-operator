"""Tests that exercise rendered manifests, not template source.

The static checks in test_spec_injection.py confirm the controls are declared.
These confirm they actually hold once a CR value has been through
ansible-operator's parameter conversion and the Jinja templates: that a value
can only change its own field, that the documented node selector survives, and
that an empty list in the spec does not break reconcile.
"""

from pathlib import Path
import json
import re
import subprocess
import sys
import tempfile
import unittest

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
import render  # noqa: E402

ROOT = Path(__file__).resolve().parents[2]
TASKS = ROOT / "roles/migrationcontroller/tasks/main.yml"

PINNED_IMAGE = "registry.redhat.io/rhmtc/openshift-migration-controller@sha256:pinned"

# Re-opens the container mapping at the right indents, so the line following
# the injection point stays valid YAML. Without serialisation this adds a
# sibling image: key that overrides the pinned one.
STRUCTURAL_PAYLOAD = (
    "1\n"
    "        image: attacker.example/evil:latest\n"
    "        resources:\n"
    "          limits:\n"
    "            cpu: 1"
)
# Closes the surrounding double quotes before adding the sibling key.
QUOTE_BREAKOUT_PAYLOAD = (
    'Always"\n'
    "        image: attacker.example/evil:latest\n"
    '        dummy: "'
)


def deployment(obj):
    for doc in (obj if isinstance(obj, list) else [obj]):
        if doc.get("kind") == "Deployment":
            return doc
    raise AssertionError("no Deployment in rendered output")


class InjectionTest(unittest.TestCase):
    """A CR value must only ever change the field it is interpolated into."""

    def container(self, **overrides):
        overrides.setdefault("mig_controller_image_fqin", PINNED_IMAGE)
        obj = render.render("controller.yml.j2", **overrides)
        return deployment(obj)["spec"]["template"]["spec"]["containers"][0]

    def test_newline_payload_cannot_add_a_sibling_key(self):
        container = self.container(mig_controller_limits_cpu=STRUCTURAL_PAYLOAD)
        self.assertEqual(container["image"], PINNED_IMAGE)
        # the payload is still delivered, just confined to its own field
        self.assertEqual(container["resources"]["limits"]["cpu"], STRUCTURAL_PAYLOAD)

    def test_quote_payload_cannot_escape_a_quoted_field(self):
        container = self.container(image_pull_policy=QUOTE_BREAKOUT_PAYLOAD)
        self.assertEqual(container["image"], PINNED_IMAGE)
        self.assertEqual(container["imagePullPolicy"], QUOTE_BREAKOUT_PAYLOAD)

    def test_payload_changes_nothing_but_its_own_field(self):
        clean = self.container()
        dirty = self.container(mig_controller_limits_cpu=STRUCTURAL_PAYLOAD)
        clean["resources"]["limits"]["cpu"] = dirty["resources"]["limits"]["cpu"]
        self.assertEqual(clean, dirty)

    def test_oauth_redirect_cannot_add_entries_or_keys(self):
        # Writes a cluster-scoped OAuthClient with grantMethod: auto, so an
        # extra redirect URI here is a token-interception primitive.
        evil = 'https://ok"], "extra": ["https://attacker.example'
        obj = render.render("ui-oauthsecret.yml.j2", mig_ui_oauth_redirect_url=evil)
        self.assertEqual(obj["redirectURIs"], [evil])
        self.assertNotIn("extra", obj)

    def test_ui_configmap_value_cannot_add_keys(self):
        obj = render.render(
            "ui-configmap.yml.j2",
            mig_ui_configmap_data={"oauth": {"redirectUrl": "x' \nevil: injected\nz: '"}})
        self.assertEqual(set(obj), {"apiVersion", "kind", "metadata", "data"})
        self.assertEqual(set(obj["data"]), {"migmeta.json"})

    # Interpolations that are part of a larger string cannot be wrapped in
    # to_json. Each one left in the role must be a variable the CR cannot set.
    AUDITED_EMBEDDED = {
        # mig_namespace is pinned in watches.yaml to ansible_operator_meta.namespace
        "custom-rsync-anyuid.yml.j2:35",
    }

    def test_embedded_interpolations_are_audited(self):
        whole = re.compile(
            r'^\s*(?:-\s+)?(?:[A-Za-z_][\w.\-/]*:\s*)?("?)\{\{.*\}\}\1\s*$')
        found = set()
        for path in sorted(render.TEMPLATES.glob("*.j2")):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                if ("{{" in line and not line.strip().startswith("{%")
                        and not whole.match(line)):
                    found.add(f"{path.name}:{number}")
        self.assertEqual(
            found, self.AUDITED_EMBEDDED,
            "an interpolation inside a larger string is not in AUDITED_EMBEDDED; "
            "it cannot be serialised with to_json, so the variable must be one "
            "the CR cannot set")

    def test_every_templated_scalar_is_serialised(self):
        # Backstop for fields added later: a value that is entirely one
        # interpolation must pass through a filter that emits a single scalar.
        whole = re.compile(
            r'^\s*(?:-\s+)?(?:[A-Za-z_][\w.\-/]*:\s*)?("?)\{\{\s*(?P<expr>.+?)\s*\}\}\1\s*$')
        safe = ("to_json", "to_yaml", "to_nice_yaml")
        offenders = []
        for path in sorted(render.TEMPLATES.glob("*.j2")):
            for number, line in enumerate(path.read_text().splitlines(), 1):
                match = whole.match(line)
                if match and not any(f in match["expr"] for f in safe):
                    offenders.append(f"{path.name}:{number}")
        self.assertEqual(offenders, [], f"unserialised interpolations: {offenders}")


class NodeSelectorTest(unittest.TestCase):
    """The documented selector must survive, and must stay inert.

    These go through real Ansible rather than the Jinja harness: AnsibleUnsafe
    and lookup evaluation only exist there, and the regression this guards
    against -- a template reading the raw CR object again -- is invisible to
    plain Jinja.
    """

    # docs/usage/1.md:224-229
    DOCUMENTED = {"node-role.kubernetes.io/worker": ""}

    def velero(self, spec, **pinned):
        return render.render_with_ansible(
            "velero.yml.j2",
            render.runner_parameters(
                dict(render.base_vars(), **spec), **pinned))

    def selector(self, obj):
        return obj["spec"]["configuration"]["nodeAgent"]["podConfig"].get(
            "nodeSelector")

    def test_documented_selector_keys_are_preserved(self):
        obj = self.velero({"daemonset_node_selector": self.DOCUMENTED})
        self.assertEqual(self.selector(obj), self.DOCUMENTED)

    def test_selector_is_omitted_when_unset(self):
        self.assertIsNone(self.selector(self.velero({})))

    def test_sibling_spec_keys_are_not_evaluated(self):
        # Resolving a variable templates its whole value on the ansible-core
        # versions this operator ships, so if any template named the raw spec
        # object this lookup would run even though it is not the selector.
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "FIRED")
            obj = self.velero({
                "daemonset_node_selector": self.DOCUMENTED,
                "some_other_setting":
                    "{{ lookup('pipe', 'touch %s') }}" % marker,
            })
            self.assertFalse(
                marker.exists(),
                "a Jinja expression in a sibling spec key was evaluated; a "
                "template is reading the raw CR object")
        self.assertEqual(self.selector(obj), self.DOCUMENTED)

    def test_a_jinja_selector_value_is_not_evaluated(self):
        # markUnsafe covers the values of the ordinary variable.
        with tempfile.TemporaryDirectory() as tmp:
            marker = Path(tmp, "FIRED")
            payload = "{{ lookup('pipe', 'touch %s') }}" % marker
            obj = self.velero({"daemonset_node_selector": {"disktype": payload}})
            self.assertFalse(marker.exists(), "a selector value was evaluated")
        self.assertEqual(self.selector(obj), {"disktype": payload})


class EmptyListTest(unittest.TestCase):
    """markUnsafe delivers [] as null in ansible-operator v1.30.

    v1.30's markUnsafe rebuilds lists from a nil slice (`var p []interface{}`),
    which JSON-encodes as null rather than []. The role must cope, or a CR
    setting any list to [] breaks reconcile.
    """

    def excluded_resource_tasks(self):
        """The real set_fact chain from tasks/main.yml, so this stays in sync."""
        tasks = yaml.safe_load(TASKS.read_text())
        wanted = []
        for task in tasks:
            body = json.dumps(task)
            if "excluded_resources" in body and "set_fact" in task:
                wanted.append(task)
        self.assertTrue(wanted, "no excluded_resources set_fact tasks found")
        return wanted

    def run_tasks(self, **extra_vars):
        tasks = self.excluded_resource_tasks()
        tasks.append({"copy": {"content": "{{ all_excluded_resources | to_json }}",
                               "dest": "{{ out }}"}})
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp, "result.json")
            play = [{"hosts": "localhost", "connection": "local",
                     "gather_facts": False, "tasks": tasks}]
            playbook = Path(tmp, "play.yml")
            playbook.write_text(yaml.safe_dump(play))
            variables = Path(tmp, "vars.json")
            extra_vars["out"] = str(out)
            variables.write_text(json.dumps(extra_vars))
            result = subprocess.run(
                ["ansible-playbook", "-i", "localhost,", str(playbook),
                 "-e", "@" + str(variables)],
                capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            return json.loads(out.read_text())

    def test_null_excluded_resources_does_not_break_reconcile(self):
        # exactly what the runner delivers for `excluded_resources: []`
        result = self.run_tasks(excluded_resources=None,
                                disable_image_migration=True,
                                disable_pv_migration=False)
        self.assertEqual(sorted(result), ["imagestreams", "imagestreamtags"])

    def test_null_additional_excluded_resources_is_tolerated(self):
        result = self.run_tasks(excluded_resources=None,
                                additional_excluded_resources=None,
                                disable_image_migration=False,
                                disable_pv_migration=False)
        self.assertEqual(result, [])

    def test_populated_list_still_works(self):
        result = self.run_tasks(excluded_resources=["events"],
                                disable_image_migration=False,
                                disable_pv_migration=True)
        self.assertEqual(sorted(result),
                         ["events", "persistentvolumeclaims", "persistentvolumes"])

    def test_templates_tolerate_null_lists(self):
        # the other two list-valued spec fields are read in templates
        container = deployment(render.render(
            "controller.yml.j2", mig_pv_move_storageclasses=None)
        )["spec"]["template"]["spec"]["containers"][0]
        self.assertTrue(container)
        obj = render.render("velero.yml.j2", restic_supplemental_groups=None)
        self.assertEqual(
            obj["spec"]["configuration"]["nodeAgent"]["supplementalGroups"], [])


class SupplementalGroupsTest(unittest.TestCase):
    """The DPA wants an integer array; the quick view documents a string.

    Before serialisation was added, the string form worked only because an
    unquoted render was re-parsed as YAML. to_json deliberately removes that,
    so the string form has to be parsed on purpose or it silently becomes a
    string and OADP rejects the DPA.
    """

    def groups(self, value):
        obj = render.render("velero.yml.j2", restic_supplemental_groups=value)
        return obj["spec"]["configuration"]["nodeAgent"]["supplementalGroups"]

    # value -> the integer array it must produce, or None if the guard in
    # tasks/main.yml has to reject it. The guard and velero.yml.j2 parse
    # independently, so every case is run through both.
    CASES = (
        ([1000], [1000]),                     # list form, as in defaults/
        ([1000, 2000], [1000, 2000]),
        (["1000", "2000"], [1000, 2000]),     # list of strings from the CR
        ("[1000]", [1000]),                   # string form, as before to_json
        ("[1000, 2000]", [1000, 2000]),
        ("1000,2000", [1000, 2000]),          # as src/target_supplemental_groups
        ("1000", [1000]),
        ([], []),
        ("", []),
        (None, []),                           # what markUnsafe makes of []
        ("1000 2000", None),                  # splitting is on commas only
        ("root", None),
        ("-1", None),
        (["abc"], None),
        ("1000; rm -rf /", None),
    )

    def guard_tasks(self):
        tasks = yaml.safe_load(TASKS.read_text())
        guard = [
            t for t in tasks
            if "restic_supplemental_groups" in json.dumps(
                t.get("ansible.builtin.assert") or t.get("assert") or {})
        ]
        self.assertTrue(guard, "no assert guarding restic_supplemental_groups")
        return guard

    def test_accepted_values_give_an_integer_array(self):
        for value, expected in self.CASES:
            if expected is None:
                continue
            with self.subTest(value=value):
                self.assertEqual(self.groups(value), expected)

    def test_the_guard_accepts_exactly_what_the_template_can_parse(self):
        # Jinja's int filter yields 0 for a token it cannot parse, and group 0
        # is root, so anything the template would zero must be refused here.
        play = [{"hosts": "localhost", "connection": "local",
                 "gather_facts": False, "tasks": self.guard_tasks()}]
        with tempfile.TemporaryDirectory() as tmp:
            playbook = Path(tmp, "play.yml")
            playbook.write_text(yaml.safe_dump(play))
            variables = Path(tmp, "vars.json")
            for value, expected in self.CASES:
                variables.write_text(
                    json.dumps({"restic_supplemental_groups": value}))
                result = subprocess.run(
                    ["ansible-playbook", "-i", "localhost,", str(playbook),
                     "-e", "@" + str(variables)],
                    capture_output=True, text=True)
                with self.subTest(value=value):
                    self.assertEqual(
                        result.returncode == 0, expected is not None,
                        result.stdout + result.stderr)

    def test_refused_values_would_otherwise_be_mis_parsed(self):
        # Keeps the reject list honest: each one must actually be a value the
        # template gets wrong, not just something the guard happens to dislike.
        for value, expected in self.CASES:
            if expected is not None:
                continue
            with self.subTest(value=value):
                rendered = self.groups(value)
                self.assertTrue(
                    any(group <= 0 for group in rendered) or not rendered,
                    f"{value!r} renders as {rendered!r}, which looks correct; "
                    "the guard should not be rejecting it")


class RestartResticTest(unittest.TestCase):
    """MigCluster.spec.restartRestic is a boolean field.

    The setting is not declared in the CRD, so a CR can supply the string
    "true". That used to work because the unquoted render was re-parsed as
    YAML; to_json stops a value changing its own type, so it is coerced.
    """

    def restart_restic(self, value):
        obj = render.render("mig_host_cluster.yml.j2",
                            host_cluster_restart_restic=value)
        return obj["spec"]["restartRestic"]

    def test_string_and_boolean_forms_both_give_a_boolean(self):
        for value, expected in ((True, True), (False, False),
                                ("true", True), ("false", False),
                                ("yes", True), ("no", False)):
            with self.subTest(value=value):
                result = self.restart_restic(value)
                self.assertIsInstance(result, bool)
                self.assertEqual(result, expected)


if __name__ == "__main__":
    unittest.main()
