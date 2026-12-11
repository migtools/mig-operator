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
