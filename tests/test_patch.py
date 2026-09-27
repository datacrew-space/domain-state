"""RFC 7396 merge patch models generated per class (R11)."""

from __future__ import annotations

import pytest

from domain_state.errors import ValidationFailedError
from domain_state.fields import FieldClass, field_class_of
from domain_state.patch import apply_patch, make_create_model, make_patch_model, parse_patch
from examples.estimate_domain import Estimate, LineItem
from tests.research_domain import Project

CURRENT = {"title": "Tile", "quantity": 2.0, "notes": "grey", "cost": {"material": 10.0, "labor": 5.0}}


def test_omitted_fields_are_unchanged():
    patch = parse_patch(LineItem, {"quantity": 3})
    assert apply_patch(CURRENT, patch) == {**CURRENT, "quantity": 3.0}


def test_explicit_null_clears_an_optional_field():
    patch = parse_patch(LineItem, {"notes": None})
    assert apply_patch(CURRENT, patch)["notes"] is None


def test_null_on_a_required_field_is_refused():
    patch = parse_patch(LineItem, {"title": None})
    with pytest.raises(ValidationFailedError) as err:
        apply_patch(CURRENT, patch)
    assert err.value.field == "title"


def test_unknown_key_is_rejected():
    with pytest.raises(ValidationFailedError) as err:
        parse_patch(LineItem, {"colour": "red"})
    assert err.value.field == "colour"


def test_value_objects_are_patched_by_field():
    patch = parse_patch(LineItem, {"cost": {"labor": 40}})
    assert apply_patch(CURRENT, patch)["cost"] == {"material": 10.0, "labor": 40.0}


def test_null_inside_a_value_object_follows_the_same_rule():
    current = {"title": "P", "summary": {"headline": "h", "detail": "d", "score": 1}}
    cleared = apply_patch(current, parse_patch(Project, {"summary": {"detail": None}}))
    assert cleared["summary"] == {"headline": "h", "detail": None, "score": 1}
    with pytest.raises(ValidationFailedError) as err:
        apply_patch(current, parse_patch(Project, {"summary": {"headline": None}}))
    assert err.value.field == "summary.headline"


def test_patch_schema_offers_open_and_guarded_fields_but_not_derived_system_or_lifecycle():
    props = make_patch_model(LineItem).model_json_schema()["properties"]
    assert {"title", "quantity", "cost", "notes", "approved_by", "derived_from"} <= set(props)
    assert not {"id", "total", "status", "verdict", "position", "parent_id", "regenerable"} & set(props)


def test_root_patch_model_excludes_collections():
    props = make_patch_model(Estimate).model_json_schema()["properties"]
    assert set(props) == {"title", "tax_rate"}


def test_create_model_requires_what_the_item_requires():
    schema = make_create_model(LineItem).model_json_schema()
    assert schema["required"] == ["title"]
    assert "status" not in schema["properties"] and "total" not in schema["properties"]


def test_field_classes_are_introspectable_and_in_the_json_schema():
    assert field_class_of(LineItem, "approved_by").field_class is FieldClass.guarded
    assert field_class_of(LineItem, "approved_by").roles == {"owner", "editor"}
    assert field_class_of(LineItem, "total").field_class is FieldClass.derived
    assert field_class_of(LineItem, "title").field_class is FieldClass.open
    assert field_class_of(LineItem, "id").field_class is FieldClass.immutable
    schema = LineItem.model_json_schema()["properties"]
    assert schema["approved_by"]["x-field-class"] == "guarded"
    assert schema["approved_by"]["x-roles"] == ["editor", "owner"]
