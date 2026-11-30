"""Resolver policy and effective snapshots (SPEC.md section 6)."""

from __future__ import annotations

from aiset.descriptor import compile_descriptor, node_at
from aiset.jsonsrc import Document, TemplateRef
from aiset.resolver import MISSING, Resolver, build_effective, effective_at
from aiset.validator import validate_document

DESCRIPTOR = """
{
  descriptor_version: "1.0",
  root: {
    type: "object",
    children: {
      plain: { type: "string" },
      templated: { type: "string", env: { allowed: true, convert: "string" } },
      number: { type: "int", env: { allowed: true, convert: "int" } },
      real: { type: "number", env: { allowed: true, convert: "number" } },
      flag: { type: "bool", env: { allowed: true, convert: "bool" } },
      not_allowed: { type: "string" },
      with_default: { type: "string", default: "fallback" },
      nested: {
        type: "object",
        children: { inner: { type: "int", default: 7 } },
      },
    },
  },
}
"""


def resolve(config_text: str, **kwargs):
    descriptor = compile_descriptor(DESCRIPTOR, strict=True)
    document = Document(config_text)
    stored = document.stored_value(document.root)
    resolver = Resolver(
        overrides=kwargs.get("overrides", {}),
        dotenv=kwargs.get("dotenv", {}),
        environ=kwargs.get("environ", {}),
    )
    return build_effective(stored, descriptor.root, resolver)


def test_inline_default_is_used_when_unset():
    effective, issues = resolve('{ templated: "${MISSING:-fallback}" }')
    assert effective["templated"] == "fallback"
    assert not [issue for issue in issues if issue.severity == "error"]


def test_empty_value_falls_back_to_the_inline_default():
    effective, _ = resolve('{ templated: "${VAR:-fallback}" }', environ={"VAR": ""})
    assert effective["templated"] == "fallback"


def test_plain_placeholder_is_empty_when_unset():
    effective, _ = resolve('{ templated: "${MISSING}" }')
    assert effective["templated"] == ""


def test_process_environment_wins_over_dotenv():
    effective, _ = resolve('{ templated: "${VAR}" }', environ={"VAR": "from-env"}, dotenv={"VAR": "from-dotenv"})
    assert effective["templated"] == "from-env"


def test_dotenv_wins_over_inline_default():
    effective, _ = resolve('{ templated: "${VAR:-inline}" }', environ={}, dotenv={"VAR": "from-dotenv"})
    assert effective["templated"] == "from-dotenv"


def test_overrides_win_over_the_process_environment():
    effective, _ = resolve(
        '{ templated: "${VAR}" }', overrides={"VAR": "override"}, environ={"VAR": "from-env"}
    )
    assert effective["templated"] == "override"


def test_config_default_is_the_last_resort():
    """An absent field falls back to the config default, never to the environment."""
    effective, _ = resolve("{}")
    assert effective["with_default"] == "fallback"
    # A present value wins over the default, even when it resolves to empty.
    effective, _ = resolve('{ templated: "${UNSET}" }')
    assert effective["templated"] == ""


def test_defaults_do_not_create_absent_parents():
    effective, _ = resolve("{}")
    assert "nested" not in effective
    effective, _ = resolve("{ nested: {} }")
    assert effective["nested"]["inner"] == 7


def test_absent_optional_field_gets_the_config_default():
    effective, _ = resolve("{}")
    assert effective["with_default"] == "fallback"


def test_numeric_conversion():
    effective, issues = resolve('{ number: ${NUM} }', environ={"NUM": "42"})
    assert effective["number"] == 42 and isinstance(effective["number"], int)
    assert not [issue for issue in issues if issue.severity == "error"]


def test_numeric_conversion_rejects_non_numbers():
    _, issues = resolve('{ number: ${NUM} }', environ={"NUM": "abc"})
    assert any(issue.rule == "env_conversion" for issue in issues)


def test_numeric_conversion_rejects_out_of_range_values():
    _, issues = resolve('{ number: ${NUM} }', environ={"NUM": "9007199254740992"})
    assert any(issue.rule == "env_conversion" for issue in issues)


def test_boolean_conversion_accepts_only_true_and_false():
    effective, issues = resolve('{ flag: ${FLAG} }', environ={"FLAG": "true"})
    assert effective["flag"] is True
    _, issues = resolve('{ flag: ${FLAG} }', environ={"FLAG": "yes"})
    assert any(issue.rule == "env_conversion" for issue in issues)


def test_number_conversion():
    effective, issues = resolve('{ real: ${REAL} }', environ={"REAL": "1.5"})
    assert effective["real"] == 1.5
    _, issues = resolve('{ real: ${REAL} }', environ={"REAL": "inf"})
    assert any(issue.rule == "env_conversion" for issue in issues)


def test_numeric_env_conversions_use_ascii_decimals():
    """Reject language-specific digit spellings but allow signed scientific decimals."""
    for text in ("1_0", "\u0662\u0660"):
        _, issues = resolve("{number:${N}, real:${N}}", environ={"N": text})
        assert [(i.path, i.rule) for i in issues] == [
            ("/number", "env_conversion"), ("/real", "env_conversion")]
    value, issues = resolve("{real:${N}}", environ={"N": "-.5e+1"})
    assert not issues and value["real"] == -5.0


def test_unquoted_placeholder_requires_env_allowed():
    _, issues = resolve('{ not_allowed: ${VAR} }', environ={"VAR": "x"})
    assert any(issue.rule == "env_not_allowed" for issue in issues)


def test_disabled_placeholder_inside_a_string_stays_literal():
    effective, issues = resolve('{ not_allowed: "${VAR}" }', environ={"VAR": "x"})
    assert effective["not_allowed"] == "${VAR}"
    assert not [issue for issue in issues if issue.severity == "error"]


def test_environment_cannot_inject_structure():
    document = Document('{ templated: "${VAR}" }')
    stored = document.stored_value(document.root)
    assert isinstance(stored["templated"], str)
    effective, _ = build_effective(
        stored, compile_descriptor(DESCRIPTOR, strict=True).root,
        Resolver(overrides={"VAR": '{"injected": true}'}, dotenv={}, environ={}),
    )
    assert effective["templated"] == '{"injected": true}'
    assert "injected" not in effective


def test_substitution_is_single_pass():
    effective, _ = resolve('{ templated: "${VAR}" }', overrides={"VAR": "${OTHER}"}, dotenv={}, environ={})
    assert effective["templated"] == "${OTHER}"


def test_provenance_reports_the_variable_name_only():
    descriptor = compile_descriptor(DESCRIPTOR, strict=True)
    document = Document('{ templated: "${SECRET_NAME:-x}", with_default: "y" }')
    stored = document.stored_value(document.root)
    provenance: dict = {}
    build_effective(stored, descriptor.root, Resolver(environ={}, dotenv={}, overrides={}), provenance=provenance)
    assert provenance["/templated"] == {"kind": "environment", "variable": "SECRET_NAME", "source": "inline_default"}
    assert "/with_default" in provenance


def test_nested_and_adjacent_references_report_all_contributors():
    descriptor = compile_descriptor(DESCRIPTOR, strict=True)
    document = Document('{ templated: "${A:-${B}}${C}" }')
    provenance = {}
    value, issues = build_effective(
        document.stored_value(document.root),
        descriptor.root,
        Resolver(overrides={"C": "tail"}, environ={"B": "inner"}, dotenv={}),
        provenance=provenance,
    )
    assert not issues
    assert value["templated"] == "innertail"
    assert provenance["/templated"] == {
        "kind": "environment",
        "variables": [
            {"name": "A", "source": "inline_default"},
            {"name": "B", "source": "env"},
            {"name": "C", "source": "override"},
        ],
        "source": "override",
    }


def test_nested_default_is_not_read_when_outer_value_is_set():
    effective, _ = resolve(
        '{ templated: "${A:-${B}}" }',
        environ={"A": "outer", "B": "inner"},
    )
    assert effective["templated"] == "outer"


def test_malformed_nested_reference_is_skipped_as_one_unit():
    effective, _ = resolve(
        '{ templated: "${A:-${BROKEN!}}${GOOD}" }',
        environ={"GOOD": "ok"},
    )
    assert effective["templated"] == "${A:-${BROKEN!}}ok"


def test_unquoted_nested_template_resolves():
    effective, _ = resolve(
        "{ templated: ${A:-${B:-fallback}} }",
        environ={},
    )
    assert effective["templated"] == "fallback"


def test_union_member_tries_conversions_in_declaration_order():
    descriptor = compile_descriptor(
        """{descriptor_version:"1.0",root:{type:"object",children:{
          choice:{type:"union",children_options:[
            {type:"object",children:{value:{type:"int",env:{allowed:true,convert:"int"}}}},
            {type:"object",children:{value:{type:"string",env:{allowed:true,convert:"string"}}}}
          ]}}}}"""
    )
    for raw, environment, expected in (
        ("${VALUE}", "42", 42),
        ('"${VALUE}"', "text", "text"),
    ):
        document = Document("{choice:{value:" + raw + "}}")
        value, issues = build_effective(
            document.stored_value(document.root),
            descriptor.root,
            Resolver(environ={"VALUE": environment}, dotenv={}, overrides={}),
        )
        assert not issues
        assert value["choice"]["value"] == expected


def test_forbidden_dynamic_keys_get_no_defaults_or_substitutions():
    descriptor = compile_descriptor(
        """{descriptor_version:"1.0",root:{type:"object",children:{
          values:{type:"object",key_pattern:"^[a-z]+$",
            additional_children:{type:"object",children:{
              inner:{type:"int",default:7},
              env:{type:"string",env:{allowed:true}}
            }}}
        }}}"""
    )
    document = Document(
        '{values:{allowed:{},Bad:{env:"${SECRET}"}}}'
    )
    provenance = {}
    value, issues = build_effective(
        document.stored_value(document.root),
        descriptor.root,
        Resolver(environ={"SECRET": "hidden"}, dotenv={}, overrides={}),
        provenance=provenance,
    )
    assert not issues
    assert value["values"]["allowed"]["inner"] == 7
    assert value["values"]["Bad"] == {"env": "${SECRET}"}
    assert "/values/Bad/env" not in provenance


def test_effective_at_returns_default_for_absent_leaves():
    descriptor = compile_descriptor(DESCRIPTOR, strict=True)
    value, issues = effective_at(MISSING, node_at(descriptor, "/with_default"), Resolver(environ={}), "/x")
    assert value == "fallback" and not issues


def test_array_defaults_and_their_origin_follow_the_positional_hint():
    """Use the last option for overflow items; explicit values remain file-owned."""
    descriptor = compile_descriptor("""{descriptor_version:'1.0',root:{
      type:'array', children_options:[
        {type:'object',children:{a:{type:'int',default:1}}},
        {type:'object',children:{b:{type:'int',default:2}}}]}}""")
    provenance = {}
    value, issues = build_effective([{}, {}, {"b": 3}], descriptor.root,
                                    Resolver(environ={}), provenance=provenance)
    assert not issues and value == [{"a": 1}, {"b": 2}, {"b": 3}]
    assert provenance == {"/0/a": {"kind": "default"}, "/1/b": {"kind": "default"},
                          "/2/b": {"kind": "file"}}


def test_effective_snapshot_passes_validation():
    effective, issues = resolve('{ number: 1, nested: { inner: 2 } }', environ={})
    assert not validate_document(effective, compile_descriptor(DESCRIPTOR, strict=True).root)


def test_template_reference_is_kept_in_the_stored_tree():
    document = Document("{ number: ${NUM} }")
    stored = document.stored_value(document.root)
    assert stored["number"] == TemplateRef("NUM", None)

# --------------------------------------------------------------------------
# quoted placeholders with a non-string conversion (regression)
# --------------------------------------------------------------------------


def test_quoted_placeholder_is_converted_to_a_number():
    """A quoted placeholder resolves and converts exactly like the unquoted one."""
    effective, issues = resolve('{ number: "${NUM}" }', environ={"NUM": "42"})
    assert effective["number"] == 42 and isinstance(effective["number"], int)
    assert not [issue for issue in issues if issue.severity == "error"]


def test_quoted_placeholder_conversion_reports_a_non_number():
    _, issues = resolve('{ number: "${NUM}" }', environ={"NUM": "abc"})
    assert any(issue.rule == "env_conversion" for issue in issues)


def test_quoted_placeholder_is_converted_to_a_bool():
    effective, issues = resolve('{ flag: "${FLAG}" }', environ={"FLAG": "true"})
    assert effective["flag"] is True
    assert not [issue for issue in issues if issue.severity == "error"]


def test_quoted_placeholder_uses_the_inline_default_for_conversion():
    effective, issues = resolve('{ number: "${NUM:-7}" }')
    assert effective["number"] == 7
    assert not [issue for issue in issues if issue.severity == "error"]


# --------------------------------------------------------------------------
# a union as the type of an object member (regression)
# --------------------------------------------------------------------------

UNION_DESCRIPTOR = """
{
  descriptor_version: "1.0",
  root: {
    type: "object",
    children: {
      items: {
        type: "object",
        additional_children: {
          type: "union",
          children_options: [
            { type: "object", children: { enabled: { type: "bool" } } },
            {
              type: "object",
              children: {
                label: { type: "string", env: { allowed: true, convert: "string" } },
                port: { type: "int", env: { allowed: true, convert: "int" } },
              },
            },
          ],
        },
      },
    },
  },
}
"""


def resolve_union(config_text: str, **kwargs):
    """Effective value plus every error a service would report for it."""
    descriptor = compile_descriptor(UNION_DESCRIPTOR, strict=True)
    document = Document(config_text)
    stored = document.stored_value(document.root)
    resolver = Resolver(
        overrides=kwargs.get("overrides", {}),
        dotenv=kwargs.get("dotenv", {}),
        environ=kwargs.get("environ", {}),
    )
    effective, issues = build_effective(stored, descriptor.root, resolver)
    if not [issue for issue in issues if issue.severity == "error"]:
        issues = list(issues) + validate_document(effective, descriptor.root)
    return effective, issues


def test_unquoted_placeholder_below_a_union_member_is_resolved():
    """Regression: this used to be reported as env_not_allowed and broke the load."""
    effective, issues = resolve_union("{ items: { a: { port: ${PORT} } } }", environ={"PORT": "9"})
    assert effective["items"]["a"]["port"] == 9
    assert not [issue for issue in issues if issue.severity == "error"]


def test_quoted_placeholder_below_a_union_member_is_resolved():
    effective, issues = resolve_union('{ items: { a: { port: "${PORT}" } } }', environ={"PORT": "9"})
    assert effective["items"]["a"]["port"] == 9
    assert not [issue for issue in issues if issue.severity == "error"]


def test_union_member_picks_the_alternative_that_fits_the_value():
    """A string member is resolved by the alternative that declares it as a string."""
    effective, issues = resolve_union('{ items: { a: { label: "${NAME}" } } }', environ={"NAME": "x"})
    assert effective["items"]["a"]["label"] == "x"
    assert not [issue for issue in issues if issue.severity == "error"]


def test_union_member_validation_is_still_authoritative():
    """Resolution picks a node; validation still accepts only a fitting alternative."""
    _, issues = resolve_union("{ items: { a: { port: 'not a number' } } }")
    assert [issue for issue in issues if issue.severity == "error"]


# --------------------------------------------------------------------------
# heterogeneous arrays: alternatives are resolved positionally
# --------------------------------------------------------------------------

HETEROGENEOUS_DESCRIPTOR = """
{
  descriptor_version: "1.0",
  root: {
    type: "object",
    children: {
      steps: {
        type: "array",
        description: "One alternative per position",
        children_options: [
          { type: "object", children: { op: { type: "string" } } },
          { type: "object", children: { url: { type: "string", env: { allowed: true, convert: "string" } } } },
          { type: "int" },
        ],
      },
    },
  },
}
"""


def _resolve_heterogeneous(config_text: str, **kwargs):
    descriptor = compile_descriptor(HETEROGENEOUS_DESCRIPTOR, strict=True)
    document = Document(config_text)
    stored = document.stored_value(document.root)
    resolver = Resolver(
        overrides=kwargs.get("overrides", {}),
        dotenv=kwargs.get("dotenv", {}),
        environ=kwargs.get("environ", {}),
    )
    return build_effective(stored, descriptor.root, resolver)


def test_heterogeneous_array_resolves_each_item_with_its_own_alternative():
    effective, issues = _resolve_heterogeneous(
        '{ steps: [ { op: "run" }, { url: "${URL}" }, 3 ] }', environ={"URL": "http://x"}
    )
    assert effective["steps"] == [{"op": "run"}, {"url": "http://x"}, 3]
    assert not [issue for issue in issues if issue.severity == "error"]


def test_heterogeneous_array_item_beyond_the_last_alternative_uses_the_last_one():
    effective, _issues = _resolve_heterogeneous("{ steps: [ { op: 'a' }, 1, 2, 3 ] }")
    assert effective["steps"] == [{"op": "a"}, 1, 2, 3]


def test_heterogeneous_array_validation_accepts_any_alternative():
    """Positional resolution is a hint; validation still accepts every shape."""
    _value, issues = _resolve_heterogeneous("{ steps: [ { op: 'a' }, { url: 'u' }, 3 ] }")
    assert not [issue for issue in issues if issue.severity == "error"]


def test_descriptor_node_lookup_and_the_resolver_agree_on_the_item_alternative():
    from aiset.descriptor import node_at

    descriptor = compile_descriptor(HETEROGENEOUS_DESCRIPTOR, strict=True)
    assert node_at(descriptor, "/steps/0").type == "object"
    assert node_at(descriptor, "/steps/2").type == "int"
    # A shorter list of alternatives than items keeps resolving, never indexing out.
    assert node_at(descriptor, "/steps/5").type == "int"
