"""Keep compiler symbol identity when Slither resolves same-name declarations."""

import re
from collections import Counter, defaultdict
from pathlib import PurePosixPath

_TYPE_DECLARATION = re.compile(r"t_(?:contract|struct|enum)\$_[^$]+_\$(\d+)")
_TEST_DIRS = {"test", "tests", "testing", "fixture", "fixtures", "script", "scripts"}


def _nodes(value):
    if isinstance(value, dict):
        yield value
        for child in value.values():
            yield from _nodes(child)
    elif isinstance(value, list):
        for child in value:
            yield from _nodes(child)


def _tree(source):
    return source.ast.get("ast", source.ast)


def _rename_types(node, names):
    description = node.get("typeDescriptions")
    if not description:
        return
    text = description.get("typeString")
    if not text:
        return
    replacements = defaultdict(set)
    for ref in _TYPE_DECLARATION.findall(description.get("typeIdentifier") or ""):
        if int(ref) in names:
            original, alias = names[int(ref)]
            replacements[original].add(alias)
    for original in sorted(replacements, key=len, reverse=True):
        aliases = replacements[original]
        if len(aliases) == 1:
            alias = next(iter(aliases))
            text = re.sub(r"(?<![\w$.])" + re.escape(original) + r"(?![\w$])", alias, text)
    description["typeString"] = text


def _disambiguate_unit(unit):
    declarations = [
        (source, node)
        for source in unit.source_units.values()
        for node in _tree(source).get("nodes", ())
        if node.get("nodeType") == "ContractDefinition"
    ]
    counts = Counter(node["name"] for _, node in declarations)
    used = set(counts)
    contracts, names = {}, {}
    for source, node in declarations:
        original = node["name"]
        if counts[original] < 2:
            continue
        alias = f"{original}__gptscan_{node['id']}"
        while alias in used:
            alias += "_"
        used.add(alias)
        contracts[node["id"]] = names[node["id"]] = (original, alias)
        for member in node.get("nodes", ()):
            if member.get("nodeType") in ("StructDefinition", "EnumDefinition"):
                name = member["name"]
                names[member["id"]] = (f"{original}.{name}", f"{alias}.{name}")
        # Slither uses the model name for creationCode and runtimeCode lookup.
        for table in (source.bytecodes_init, source.bytecodes_runtime, source.abis,
                      source.srcmaps_init, source.srcmaps_runtime):
            if original in table:
                table[alias] = table[original]

    if not contracts:
        return 0
    for source in unit.source_units.values():
        for node in _nodes(_tree(source)):
            ref = contracts.get(node.get("referencedDeclaration"))
            if ref:
                original, alias = ref
                for key in ("name", "namePath"):
                    value = node.get(key)
                    if value == original:
                        node[key] = alias
                    elif isinstance(value, str) and value.endswith(f".{original}"):
                        node[key] = value[: -len(original)] + alias
            declaration = names.get(node.get("id"))
            if declaration and node.get("canonicalName") == declaration[0]:
                node["canonicalName"] = declaration[1]
            if node.get("nodeType") == "ContractDefinition" and node["id"] in contracts:
                node["name"] = contracts[node["id"]][1]
            if "exportedSymbols" in node:
                symbols = defaultdict(list)
                for symbol, refs in node["exportedSymbols"].items():
                    for ref_id in refs:
                        original, alias = contracts.get(ref_id, (None, None))
                        symbols[alias if symbol == original else symbol].append(ref_id)
                node["exportedSymbols"] = dict(symbols)
            _rename_types(node, names)
    return len(contracts)


def disambiguate(compilation):
    """Rename colliding AST symbols by compiler ID in memory, leaving source unchanged."""
    return sum(_disambiguate_unit(unit) for unit in compilation.compilation_units.values())


def _test_source(name):
    path = PurePosixPath(name.lower())
    return path.name.endswith((".t.sol", ".s.sol")) or bool(
        _TEST_DIRS.intersection(path.parts[:-1])
    )


def standalone_tests(compilation, protected):
    """Identify test and script ASTs outside the production import closure."""
    removable = {}
    for unit in compilation.compilation_units.values():
        files = {_tree(source).get("id"): filename for filename, source in unit.source_units.items()}
        if None in files or len(files) != len(unit.source_units):
            continue
        pending = [ref for ref, filename in files.items() if (
            not _test_source(filename.relative)
            or filename.relative in protected
            or any(filename.absolute.endswith(f"/{name}") for name in protected)
        )]
        if not pending:
            continue
        retained = set()
        while pending:
            ref = pending.pop()
            if ref in retained:
                continue
            retained.add(ref)
            imports = [
                node.get("sourceUnit")
                for node in _tree(unit.source_units[files[ref]]).get("nodes", ())
                if node.get("nodeType") == "ImportDirective"
            ]
            if any(ref not in files for ref in imports):
                break
            pending.extend(imports)
        else:
            removable[unit] = {filename for ref, filename in files.items() if ref not in retained}
    return removable


def exclude_standalone_tests(compilation, removals):
    removed = set()
    for unit, filenames in removals.items():
        for filename in filenames:
            removed.add(filename.relative)
            del unit.source_units[filename]
    still_present = {
        filename.relative
        for unit in compilation.compilation_units.values()
        for filename in unit.source_units
    }
    return sorted(removed - still_present)
