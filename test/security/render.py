"""Render the migrationcontroller role's templates the way Ansible does.

Used by the security tests to assert properties of the *rendered manifests*
rather than of the template source, which is the only way to catch a CR value
that changes the structure of a generated object instead of just its own field.

Ansible's template lookup uses trim_blocks and keeps undefined variables
strict, so both are set here. Only the filters the role actually uses are
implemented.
"""

from pathlib import Path
import json

import yaml
from jinja2 import Environment, FileSystemLoader, StrictUndefined

ROOT = Path(__file__).resolve().parents[2]
ROLE = ROOT / "roles/migrationcontroller"
TEMPLATES = ROLE / "templates"


def _to_yaml(value):
    return yaml.safe_dump(value, default_flow_style=True).strip()


def _to_nice_yaml(value, indent=2):
    return yaml.safe_dump(value, default_flow_style=False, indent=indent).strip()


def _bool(value):
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in ("true", "yes", "on", "1")


def environment():
    env = Environment(
        loader=FileSystemLoader(str(TEMPLATES)),
        trim_blocks=True,
        undefined=StrictUndefined,
    )
    env.filters["to_yaml"] = _to_yaml
    env.filters["to_nice_yaml"] = _to_nice_yaml
    env.filters["to_json"] = lambda v: json.dumps(v)
    env.filters["bool"] = _bool
    env.filters["b64encode"] = lambda v: v
    env.filters["b64decode"] = lambda v: v
    env.filters["quote"] = lambda v: "'" + str(v).replace("'", "'\\''") + "'"
    env.filters["k8s_config_resource_name"] = lambda v: "resource-name"
    return env


def base_vars(**overrides):
    """Role defaults, with the Jinja-valued ones resolved to plausible literals."""
    defaults = yaml.safe_load((ROLE / "defaults/main.yml").read_text())
    resolved = {}
    for key, value in defaults.items():
        if isinstance(value, str) and "{{" in value:
            # defaults/ entries are env lookups or derived strings; the tests
            # care about CR-supplied values, so a literal placeholder is enough.
            resolved[key] = "placeholder-" + key.replace("_", "-")
        else:
            resolved[key] = value
    resolved.update(
        {
            "mig_namespace": "openshift-migration",
            "ansible_operator_meta": {"namespace": "openshift-migration",
                                      "name": "migration-controller"},
            "api_groups": ["security.openshift.io", "monitoring.coreos.com"],
            "_migration_openshift_io_migrationcontroller_spec": {},
            "cluster_name": "host",
            "new_dpa": True,
            "noobaa_s3_access_key_id": "AKIAEXAMPLE",
            "noobaa_s3_secret_access_key": "secretexample",
            "noobaa_mig_bucket_name": "mig-bucket",
            "controller_config_configmap": {"env": {"data": {}}},
            "noobaa_s3_url": "https://s3.example",
            "cluster_config_configmap": {"env": {"data": {}}},
            "webhook_secret": {"env": {"data": {}}},
            "all_excluded_resources": ["imagetags", "events"],
        }
    )
    resolved.update(overrides)
    return resolved


def render(template, **overrides):
    """Render one template and return the parsed object (or list, if multi-doc)."""
    text = environment().get_template(template).render(**base_vars(**overrides))
    docs = [d for d in yaml.safe_load_all(text) if d is not None]
    return docs[0] if len(docs) == 1 else docs


def render_text(template, **overrides):
    return environment().get_template(template).render(**base_vars(**overrides))


def mark_unsafe(value):
    """Mirror ansible-operator v1.30's markUnsafe, quirks included.

    Note what it does *not* do: map keys are left alone, and a list is rebuilt
    from a nil slice so an empty one encodes as null rather than [].
    """
    if isinstance(value, list):
        return [mark_unsafe(v) for v in value] or None
    if isinstance(value, dict):
        return {key: mark_unsafe(v) for key, v in value.items()}
    if isinstance(value, str):
        return {"__ansible_unsafe": value}
    return value


def runner_parameters(spec, **pinned):
    """What makeParameters() hands the role, for a given CR spec.

    watches.yaml sets snakeCaseParameters: false, so spec keys are copied
    verbatim. markUnsafe is applied to that copy only -- the raw
    _<group>_<kind>[_spec] objects are added afterwards and keep their Jinja,
    which is why no template may read them. watches.yaml vars: merge last.
    """
    watch = yaml.safe_load((ROOT / "watches.yaml").read_text())[0]
    if watch.get("snakeCaseParameters") is not False:
        # Deliberately not reimplemented here: a second copy of MapToSnake
        # could drift from the Go one and make these tests lie. If the flag is
        # ever turned back on, this harness no longer models the operator and
        # the key-preservation assertions below are meaningless.
        raise AssertionError(
            "watches.yaml no longer sets snakeCaseParameters: false; this "
            "harness only models the conversion being off")
    parameters = {key: mark_unsafe(value) for key, value in spec.items()}
    parameters["ansible_operator_meta"] = {
        "namespace": "openshift-migration", "name": "migration-controller"}
    parameters["_migration_openshift_io_migrationcontroller"] = {"spec": spec}
    parameters["_migration_openshift_io_migrationcontroller_spec"] = spec
    parameters.update(pinned)
    return parameters


def render_with_ansible(template, parameters):
    """Render through real Ansible, the way tasks/main.yml does.

    The Jinja harness above cannot see lookup evaluation or AnsibleUnsafe, so
    anything asserting that tenant input stays inert has to come through here.
    """
    import subprocess
    import tempfile

    with tempfile.TemporaryDirectory() as tmp:
        work = Path(tmp)
        (work / "templates").symlink_to(TEMPLATES)
        out = work / "rendered.yaml"
        play = [{
            "hosts": "localhost",
            "connection": "local",
            "gather_facts": False,
            "tasks": [{"copy": {"content": "{{ lookup('template', '%s') }}" % template,
                                "dest": str(out)}}],
        }]
        (work / "play.yml").write_text(yaml.safe_dump(play))
        variables = work / "vars.json"
        variables.write_text(json.dumps(parameters))
        result = subprocess.run(
            ["ansible-playbook", "-i", "localhost,", str(work / "play.yml"),
             "-e", "@" + str(variables)],
            capture_output=True, text=True, cwd=tmp)
        if result.returncode != 0:
            raise AssertionError(result.stdout + result.stderr)
        docs = [d for d in yaml.safe_load_all(out.read_text()) if d is not None]
        return docs[0] if len(docs) == 1 else docs
