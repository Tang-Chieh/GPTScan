from collections import namedtuple
from types import SimpleNamespace

from src.baseline.slither_compat import disambiguate, exclude_standalone_tests, standalone_tests


class Unit:
    def __init__(self, sources):
        self.source_units = {
            Filename(f"/project/{name}", name): SimpleNamespace(
                ast=source, bytecodes_init={}, bytecodes_runtime={},
                abis={}, srcmaps_init={}, srcmaps_runtime={},
            )
            for name, source in sources.items()
        }


Filename = namedtuple("Filename", "absolute relative")


def test_symbol_references_and_bytecode_remain_bound_to_the_compiler_id():
    first = {"nodeType": "ContractDefinition", "id": 11, "name": "Token"}
    second = {"nodeType": "ContractDefinition", "id": 21, "name": "Token"}
    refer = {
        "nodeType": "Identifier", "name": "Token", "referencedDeclaration": 21,
        "typeDescriptions": {
            "typeIdentifier": "t_type$_t_contract$_Token_$21_$",
            "typeString": "type(contract Token)",
        },
    }
    unit = Unit({
        "one.sol": {"id": 10, "nodes": [first], "exportedSymbols": {"Token": [11]}},
        "two.sol": {"id": 20, "nodes": [second], "exportedSymbols": {"Token": [21]}},
        "main.sol": {"id": 30, "nodes": [refer], "exportedSymbols": {"LocalToken": [21]}},
    })
    source = unit.source_units[Filename("/project/two.sol", "two.sol")]
    source.bytecodes_init["Token"] = "abcd"

    assert disambiguate(SimpleNamespace(compilation_units={"unit": unit})) == 2
    assert first["name"] != second["name"]
    assert refer["name"] == second["name"]
    assert refer["typeDescriptions"]["typeString"] == f"type(contract {second['name']})"
    assert refer["referencedDeclaration"] == 21
    assert source.bytecodes_init[second["name"]] == "abcd"
    assert source.ast["exportedSymbols"] == {second["name"]: [21]}


def test_only_standalone_test_roots_are_removed():
    unit = Unit({
        "contracts/Main.sol": {
            "id": 1, "nodes": [{"nodeType": "ImportDirective", "sourceUnit": 2}],
        },
        "tests/Used.sol": {"id": 2, "nodes": []},
        "test/Unused.t.sol": {"id": 3, "nodes": []},
        "scripts/Explicit.sol": {"id": 4, "nodes": []},
    })
    compilation = SimpleNamespace(compilation_units={"unit": unit})

    removals = standalone_tests(compilation, protected={"scripts/Explicit.sol"})
    assert exclude_standalone_tests(compilation, removals) == ["test/Unused.t.sol"]
    assert {name.relative for name in unit.source_units} == {
        "contracts/Main.sol", "tests/Used.sol", "scripts/Explicit.sol",
    }


def test_unknown_import_preserves_the_compilation_unit():
    unit = Unit({
        "contracts/Main.sol": {
            "id": 1, "nodes": [{"nodeType": "ImportDirective", "sourceUnit": 99}],
        },
        "test/Unused.t.sol": {"id": 2, "nodes": []},
    })
    compilation = SimpleNamespace(compilation_units={"unit": unit})

    assert standalone_tests(compilation, protected=set()) == {}
