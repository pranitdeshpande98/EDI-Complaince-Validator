import json
from pathlib import Path

import pytest
from pydantic import ValidationError

from edi_price.config.models import ConditionTypes, PartnerConfig, load_condition_types, load_partner_configs

REPO = Path(__file__).resolve().parents[1]


def test_partner_configs_load():
    cfgs = load_partner_configs(REPO / "config" / "partners")
    assert len(cfgs) == 8
    assert sum(len(c.sold_to) for c in cfgs.values()) == 12
    assert {c.doc_type for c in cfgs.values()} == {"850", "875"}


def test_condition_types():
    ct = load_condition_types(REPO / "config" / "condition_types.yaml").condition_types
    by = {c.code: c for c in ct}
    assert set(by) == {"ZOKG", "ZOKF", "ZOKT", "F340", "C310", "A260", "D240"}
    assert by["F340"].requires_pickup and by["ZOKF"].excluded_on_pickup
    assert all(c.sign == -1 for c in ct if c.category == "ALLOWANCE")


def test_json_schemas_are_up_to_date():
    for name, model in {"partner_config": PartnerConfig, "condition_types": ConditionTypes}.items():
        on_disk = json.loads((REPO / "config" / "schemas" / f"{name}.schema.json").read_text())
        assert on_disk == model.model_json_schema(), f"run: python -m edi_price.config.models ({name})"


def test_invalid_partner_config_rejected():
    import yaml
    raw = yaml.safe_load((REPO / "config" / "partners" / "northstar.yaml").read_text())
    raw["allowances"]["code_map"]["TPR"] = "ZOKG"          # allowance code mapped to a non-allowance
    with pytest.raises(ValidationError):
        PartnerConfig.model_validate(raw)
    raw = yaml.safe_load((REPO / "config" / "partners" / "northstar.yaml").read_text())
    raw["header"]["po_number"] = "beg3"
    with pytest.raises(ValidationError):
        PartnerConfig.model_validate(raw)
