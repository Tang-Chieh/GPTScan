"""Apply GPTScan's static checker rules to Slither's IR."""

import logging

from slither.analyses.data_dependency.data_dependency import is_dependent, is_tainted
from slither.core.declarations import SolidityVariableComposed
from slither.slithir.operations import Assignment, HighLevelCall, InternalCall

from .static_check import FunctionLocation

logger = logging.getLogger(__name__)

# Slither also treats tx.gasprice as a generic source. Keep the Falcon baseline's set.
GENERIC_TAINT = tuple(
    SolidityVariableComposed(name)
    for name in ("msg.sender", "msg.value", "msg.data", "tx.origin")
)


def _matching_functions(analysis, function, *, declared=False):
    if isinstance(function, FunctionLocation):
        matches = []
        for contract in analysis.contracts:
            for fn in contract.functions_declared:
                location = fn.source_mapping
                if fn.name == function.name and location.lines and location.lines[0] == function.line:
                    filename = location.filename
                    if filename.relative == function.path or filename.absolute.endswith(f"/{function.path}"):
                        matches.append((contract, fn))
        if len(matches) != 1:
            raise ValueError("cannot resolve overloaded function by source location")
        yield matches[0]
        return
    for contract in analysis.contracts:
        functions = contract.functions_declared if declared else contract.functions
        for fn in functions:
            if fn.name == function:
                yield contract, fn


def find_data_dependency(source, sink, function, analysis):
    for contract, fn in _matching_functions(analysis, function):
        selected = {}
        for node in fn.nodes:
            for ir in node.irs:
                if isinstance(ir, HighLevelCall):
                    variables = ir.arguments
                elif isinstance(ir, Assignment):
                    variables = ir.variables
                else:
                    continue
                for var in variables:
                    if var.name in (source, sink):
                        selected[var.name] = var
        # Preserve Falcon's lookup order: contract variables take precedence.
        for var in [*fn.variables, *contract.variables]:
            if var.name in (source, sink):
                selected[var.name] = var
        if source in selected and sink in selected:
            if is_dependent(selected[sink], selected[source], fn):
                return True
    return False


def first_deposit_check(current_pool_var, deposit_amount, total_share, function, analysis):
    for _, fn in _matching_functions(analysis, function):
        for node in fn.nodes:
            for ir in node.irs:
                if not isinstance(ir, (Assignment, HighLevelCall, InternalCall)):
                    continue
                try:
                    filename = fn.contract.source_mapping.filename.absolute
                    source = analysis.source_code[filename].encode("utf-8")
                    start = node.source_mapping.start
                    stop = start + node.source_mapping.length
                    text = source[start:stop].decode("utf-8")
                    if isinstance(ir, Assignment):
                        left, right = text.split("=", 1)
                        if total_share in left.strip() and deposit_amount in right.strip():
                            return True
                    elif ir.function.name.lower().endswith("mint"):
                        arguments = text[text.index("(") + 1 : text.rindex(")")]
                        if deposit_amount in arguments:
                            return True
                except (AttributeError, KeyError, TypeError, ValueError):
                    logger.debug("Could not read IR source mapping", exc_info=True)
    return False


def is_arg_taint(call, arg_index, function, analysis):
    for _, fn in _matching_functions(analysis, function, declared=True):
        if fn.is_constructor or fn.is_protected():
            continue
        for node in fn.nodes:
            for ir in node.irs:
                if not isinstance(ir, HighLevelCall) or ir.function_name != call:
                    continue
                index = {4: 1, 3: 0}.get(len(ir.arguments), arg_index)
                target = ir.arguments[index]
                if target.name == "msg.sender":
                    continue
                if is_tainted(target, fn, only_unprotected=True, ignore_generic_taint=True):
                    return True
                if any(is_dependent(target, source, fn, only_unprotected=True)
                       for source in GENERIC_TAINT):
                    return True
    return False
