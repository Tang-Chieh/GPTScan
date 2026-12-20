import subprocess
import time
import multiprocessing
from typing import List, Dict, Tuple
import logging
import os
import traceback
import json
import re
import rich
from collections import Counter
from concurrent.futures import ThreadPoolExecutor

if __package__:
    from . import rich_utils
    from .antlr4helper import parseString
    from .antlr4helper.callgraph import CallGraph
    from .query_template import prompt_multiple_choice_scenarios, prompt_single_yes_no_question
    from .utils import split_answer_section
else:
    import rich_utils
    from antlr4helper import parseString
    from antlr4helper.callgraph import CallGraph
    from query_template import prompt_multiple_choice_scenarios, prompt_single_yes_no_question
    from utils import split_answer_section
logger = logging.getLogger(__name__)
console = rich.get_console()

def ask_with_timeout(prompt, gpt4=False, timeout=90):
    from chatgpt_api import Chat

    # logger.info(">>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>")
    # logger.info(f"Sending message: \n{prompt}")
    # logger.info(">>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>>")
    pool = multiprocessing.Pool(processes=1)
    process = pool.apply_async(Chat().sendMessages, args=(prompt, gpt4))
    pool.close()
    start_time = time.time()
    while True:
        if time.time() - start_time > timeout:
            pool.terminate()
            raise TimeoutError("Timeout")
        if process.ready() == True:
            res = process.get()
            # logger.info("<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<")
            # logger.info(f"Received message: \n{res}")
            # logger.info("<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<<")
            return res


def ask_for_function_to_focus_with_feature_words_v2(source_dir: str, feature_words: List[List[str]]) -> Tuple[CallGraph, Dict[str, Dict[str, List[int]]]]:
    def contains_any(str_, iter_):
        for iter in iter_:
            if iter.lower() in str_.lower():
                return True
        return False
    # get all functions
    cg = CallGraph(source_dir)
    result = {}
    for file in cg.files:
        for contract in cg.files[file]["subcontracts"]:
            for func in contract["functions"]:
                for feature_index, features in enumerate(feature_words):
                    if contains_any(func["name"].lower(), features):
                        if file not in result:
                            result[file] = {}
                        if func["name"] not in result[file]:
                            result[file][func["name"]] = []
                        result[file][func["name"]].append(feature_index)
                    else:
                        pass

    return cg, result

class AmbiguousFunction(ValueError):
    pass


def ask_whether_has_vul_with_scenario_v9(
    src_folder: str, rules: List[dict], *, eligible=None, callgraph_output="callgraph.json",
    ask=None, on_error=None, on_event=None, workers=1, locate_overloads=False,
) -> Tuple[Dict[str, str], CallGraph, Dict]:
    cg = CallGraph(src_folder, output=callgraph_output)
    file_func_question_map = {}
    ambiguous = set()
    meta_data = {
        # 所有set都会转换成整数，即set中元素个数
        "files": 0, # 文件总数
        "contracts": 0, # 合约总数
        "functions": 0, # 函数总数
        "loc": 0, # 代码总行数
        "files_after_filter": set(), # 过滤后的文件总数
        "files_after_step_1": set(), # 第一次提问后的文件总数
        "files_after_step_2": set(), # 第二次提问后的文件总数
        "files_after_static": set(), # 静态分析后的文件总数
        "contracts_after_filter": set(), # 过滤后的合约总数
        "contracts_after_step_1": set(), # 第一次提问后的合约总数
        "contracts_after_step_2": set(), # 第二次提问后的合约总数
        "contracts_after_static": set(), # 静态分析后的合约总数
        "functions_after_filter": set(), # 过滤后的函数总数
        "functions_after_step_1": set(), # 第一次提问后的函数总数
        "functions_after_step_2": set(), # 第二次提问后的函数总数
        "functions_after_static": set(), # 静态分析后的函数总数
        "rules_loaded": len(rules), # 加载的规则总数
        "rules_types_for_step_1": set(), # 过滤后的规则总数，也就是第一次提问用到的规则总数
        "rules_types_for_step_2": set(), # 第二次提问用到的规则总数
        "rules_types_for_static": set(), # 静态分析用到的规则总数
        "rules_types_after_static": set(), # 静态分析后的有漏洞的规则总数
    }

    for file in cg.files:
        meta_data["files"] += 1
        meta_data["loc"] += len(open(file, errors="ignore").read().splitlines())
        file_func_question_map[file] = {}
        for contract in cg.files[file]["subcontracts"]:
            meta_data["contracts"] += 1
            functions = file_func_question_map[file][contract["name"]] = {}
            overloads = Counter(func["name"] for func in contract["functions"])
            locatable = {
                name for name, count in overloads.items()
                if locate_overloads and count > 1 and not cg.get_callers(name)
                and len({f["loc"]["start"] for f in contract["functions"] if f["name"] == name}) == count
            }
            for func in contract["functions"]:
                meta_data["functions"] += 1
                name = func["name"]
                # The Java graph has name-only edges. A source position identifies the
                # declaration when there are no such edges to disambiguate.
                key = f"{name}@{func['loc']['start']}" if name in locatable else name
                details = functions[key] = {}
                # ignore functions with only one line
                if int(func["loc"]["start"].split(":")[0]) == int(func["loc"]["end"].split(":")[0]):
                    continue
                func_text = "\n".join(open(file).read().splitlines()[int(
                    func["loc"]["start"].split(":")[0])-1:int(func["loc"]["end"].split(":")[0])])
                func_text_without_def = func_text[func_text.index("{")+1:func_text.rindex("}")]
                details.update(source=func_text, data=[])
                # if file in folder test
                paths = list(map(lambda x: x.lower(), os.path.split(file)))
                if "test" in paths or "tests" in paths or "testing" in paths or "unittest" in paths or "unit_test" in paths or "unit tests" in paths or "unit_testing" in paths:
                    continue
                
                for rule in rules:
                    func_name_flag = True
                    func_param_flag = True
                    func_content_flag = True
                    func_reachable_flag = False
                    func_public_flag = True
                    func_contain_any_flag = False
                    func_not_flag = True
                    function_not_inside_flag = True
                    function_not_contain_any_flag = True
                    check_only_modifier_flag = True

                    and_filter_enabled_at_least_one_flag = False
                    # func_text = "\n".join(open(file).read().splitlines()[int(func["loc"]["start"].split(":")[0])-1:int(func["loc"]["end"].split(":")[0])])
                    # file_func_question_map[file][contract["name"]][func["name"]]["source"]=func_text
                    # file_func_question_map[file][contract["name"]][func["name"]]["data"] = []
                    # if function name
                    if "functions" in rule:
                        and_filter_enabled_at_least_one_flag = True
                        func_name_flag = False
                        for func_name in rule["functions"]:
                            if func_name.lower() in func["name"].lower():
                                func_name_flag = True
                                break
                    # if function param
                    if "function_parameters" in rule:
                        and_filter_enabled_at_least_one_flag = True
                        func_param_flag = False
                        param_text = func_text[func_text.index(
                            "(")+1:func_text.index(")")]
                        for param in rule["function_parameters"]:
                            for p in param_text.split(","):
                                if param.lower() in p.split(" ")[0].lower():
                                    func_param_flag = True
                                    break
                            # if param.lower() in param_text.lower():
                            #     func_param_flag = True
                            #     break
                    # if function content
                    if "function_inside" in rule:
                        and_filter_enabled_at_least_one_flag = True
                        func_content_flag = False
                        for content in rule["function_inside"]:
                            if content.lower() in func_text_without_def.lower():
                                func_content_flag = True
                                break
                    # if function public
                    if "function_public" in rule:
                        and_filter_enabled_at_least_one_flag = True
                        func_public_flag = False
                        if func["visibility"] == "public" or func["visibility"] == "external":
                            func_public_flag = True

                    # if function contain any
                    # make sure that there is at least one list
                    if "function_contain_any" in rule and len(rule["function_contain_any"]) != 0:
                        func_contain_any_flag = True
                        for content_list in rule["function_contain_any"]:
                            tmp_flag = False
                            for content in content_list:
                                if content.lower() in func_text_without_def.lower():
                                    tmp_flag = True
                                    break
                            # if all the items in any list is not contained, then flag is False
                            func_contain_any_flag = func_contain_any_flag and tmp_flag

                    # if function not contain any
                    if "function_not_contain_any" in rule and len(rule["function_not_contain_any"]) != 0:
                        function_not_contain_any_flag = True
                        processed_text = func_text_without_def
                        if "function_not_contain_any_ignore_space_and_underline" in rule and rule["function_not_contain_any_ignore_space_and_underline"] == True:
                            processed_text = processed_text.replace("_","")
                            processed_text = processed_text.replace(" ","")
                        for content_list in rule["function_not_contain_any"]:
                            tmp_flag = False
                            for content in content_list:
                                if "function_not_contain_any_ignore_space_and_underline" in rule and rule["function_not_contain_any_ignore_space_and_underline"] == True:
                                    content = content.replace("_","")
                                    content = content.replace(" ","")
                                if content.lower() in processed_text.lower():
                                    tmp_flag = True
                                    break
                            function_not_contain_any_flag = function_not_contain_any_flag and tmp_flag\
                        # if all the items in any list is contained, then flag is False
                        function_not_contain_any_flag = not function_not_contain_any_flag
                    
                    if "not_funtion" in rule:
                        and_filter_enabled_at_least_one_flag = True
                        for content in rule["not_funtion"]:
                            if content.lower() == func["name"].lower():
                                func_not_flag = False
                                break

                    if "function_not_inside" in rule:
                        # and_filter_enabled_at_least_one_flag = True
                        for content in rule["function_not_inside"]:
                            if isinstance(content, str):
                                if content.lower() in func_text_without_def.lower():
                                    function_not_inside_flag = False
                                    break
                            elif isinstance(content, dict) and "REGEX" in content:
                                for stmt in func_text_without_def.split(";"):
                                    if re.search(content["REGEX"], stmt.replace("\n","").replace("\r","").strip()):
                                        function_not_inside_flag = False
                                        break

                    if "check_only_modifier" in rule and rule["check_only_modifier"] == True:
                        check_only_modifier_flag = True
                        # get all modifiers
                        modifier_text = func_text[func_text.index(")"):func_text.index("{")]
                        if "only" in modifier_text.lower():
                            check_only_modifier_flag = False

                    # reachable problem
                    callers = cg.get_callers(func["name"])
                    visited = set()
                    tovisit = set()
                    frozenset_origin_map = {}
                    if func['visibility'] != 'external' and func['visibility'] != 'public':
                        # callers = cg.get_callers(function)
                        callers_ = []
                        for x in callers:
                            if frozenset(x) not in frozenset_origin_map:
                                frozenset_origin_map[frozenset(x)] = x
                            callers_.append(frozenset(x))
                        tovisit.update(callers_)
                        while len(tovisit) > 0:
                            caller = tovisit.pop()
                            if caller in visited:
                                continue
                            visited.add(caller)
                            caller_detail = cg.get_function_detail(*frozenset_origin_map[caller])
                            if caller_detail is None:
                                continue
                            if caller_detail['visibility'] == 'external' or caller_detail['visibility'] == 'public':
                                func_reachable_flag = True
                                break
                            else:
                                for x in cg.get_callers(frozenset_origin_map[caller][2]):
                                    if frozenset(x) not in frozenset_origin_map:
                                        frozenset_origin_map[frozenset(x)] = x
                                    tovisit.add(frozenset(x))
                    else:
                        func_reachable_flag = True

                    # if satisfy all the condition
                    if (((func_not_flag and func_name_flag and func_param_flag and func_content_flag and func_reachable_flag and func_public_flag) and and_filter_enabled_at_least_one_flag) or func_contain_any_flag) and function_not_inside_flag and function_not_contain_any_flag and check_only_modifier_flag:
                        details["data"].append(rule)
                        meta_data["rules_types_for_step_1"].add(rule["name"])
                        if eligible is not None and file in eligible and overloads[name] > 1 and name not in locatable:
                            ambiguous.add((file, contract["name"], key))

    if on_error is not None:
        for unit in sorted(ambiguous):
            on_error("candidate_selection", unit, AmbiguousFunction("ambiguous overloaded function"))
    candidates = [
        (file, contract, function, details)
        for file, file_data in file_func_question_map.items()
        if eligible is None or file in eligible
        for contract, contract_data in file_data.items()
        for function, details in contract_data.items()
        if details and details["data"] and (file, contract, function) not in ambiguous
    ]
    if on_event is not None:
        for file, file_data in file_func_question_map.items():
            for contract, contract_data in file_data.items():
                for function, details in contract_data.items():
                    names = [rule["name"] for rule in details.get("data", ())]
                    in_scope = eligible is None or file in eligible
                    if not in_scope and not names:
                        continue
                    unit = (file, contract, function)
                    detail = cg.get_function_detail(*unit) or {}
                    on_event(
                        "selection", unit, location={
                            "file": file, "contract": contract, "function": function,
                            "range": detail.get("loc"),
                        },
                        matched_rules=names,
                        outcome=(
                            "outside_scope" if not in_scope else
                            "ambiguous_function" if unit in ambiguous else
                            "selected" if names else "filtered"
                        ),
                    )
    meta_data["candidate_functions"] = len(candidates)
    file_contract_function_res_map = {}

    def analyze(candidate):
        stages = {name: set() for name, data in meta_data.items() if isinstance(data, set)}
        result = assess_candidate(cg, candidate, stages, ask, on_error, on_event)
        return result, stages

    def merge(results):
        for (file, contract, function, _), (result, stages) in zip(candidates, results):
            if result:
                file_contract_function_res_map.setdefault(file, {}).setdefault(contract, {})[function] = result
            for name, entries in stages.items():
                meta_data[name].update(entries)

    if workers > 1:
        with ThreadPoolExecutor(max_workers=workers) as pool:
            merge(pool.map(analyze, candidates))
    else:
        merge(map(analyze, candidates))
    return file_contract_function_res_map, cg, meta_data


def scenario_answers(response, count, strict):
    answer = json.loads(response.split("}")[0] + "}")
    if strict:
        if set(answer) != {str(index) for index in range(1, count + 1)}:
            raise ValueError("incomplete scenario answer")
        for value in answer.values():
            property_answer(value, True)
    return answer


def property_answer(response, strict):
    value = response.lower()
    if strict and not value.startswith(("yes", "no")):
        raise ValueError("invalid property answer")
    return value.startswith("yes")


def assess_candidate(cg, candidate, meta_data, ask, on_error, on_event=None):
    file, contract, func_, function_data = candidate
    unit = (file, contract, func_)
    stage = "scenario"
    request_unit = unit

    query_id = 0
    details = {}

    def query(prompt, name, caller=None, **metadata):
        nonlocal stage, request_unit, query_id, details
        stage = name
        request_unit = (*unit, *caller.split("!!!")) if caller else unit
        query_id += 1
        details = dict(query_id=query_id, **metadata)
        if ask is None:
            return ask_with_timeout(prompt)
        if on_event is None:
            return ask(prompt, stage, request_unit)
        return ask(prompt, stage, request_unit, **details)

    def decision(**values):
        if on_event is not None:
            on_event(stage, request_unit, **details, **values)

    def failed(exc):
        if on_error is not None:
            on_error(stage, request_unit, exc)
            decision(outcome="failed")
        else:
            logger.error(traceback.format_exc())

    meta_data["files_after_filter"].add(file)
    meta_data["contracts_after_filter"].add(f"{file}!!!{contract}")
    meta_data["functions_after_filter"].add(f"{file}!!!{contract}!!!{func_}")
    results = {}
    try:
        # ask only function scenario
        has_property_rules = list(
            filter(lambda x: "property" in x, function_data["data"]))

        # if not need ask for scenarios, just add static check
        for rule in filter(lambda x: "property" not in x, function_data["data"]):
            if "__ONLY_FUNCTION__" not in results:
                results["__ONLY_FUNCTION__"] = {
                    "source": function_data["source"], "data": []}
            results["__ONLY_FUNCTION__"]["data"].append(
                rule)

        # if needed, ask
        if len(has_property_rules) != 0:
            if ask is None:
                console.print(rich_utils.make_prompt_panel(function_data["source"], "\n".join(list(map(lambda x: x["property"][0], has_property_rules))), "Multiple Choice Scenarios"))
            prompt = prompt_multiple_choice_scenarios(
                list(map(lambda x: x["property"][0], has_property_rules)), function_data["source"])
            res = query(prompt, "scenario", questions={str(i): r["name"] for i, r in enumerate(has_property_rules, 1)})
            answer = scenario_answers(res, len(has_property_rules), ask is not None)
            if on_event is not None:
                decision(parsed={key: property_answer(value, True) for key, value in answer.items()})
            for key, value in answer.items():
                try:
                    int_key = int(key)
                    if int_key > len(has_property_rules):
                        continue
                except:
                    logger.error("Wrong format: {}".format(key))
                    continue
                if value.lower().startswith("yes"):
                    meta_data["files_after_step_1"].add(file)
                    meta_data["contracts_after_step_1"].add(f"{file}!!!{contract}")
                    meta_data["functions_after_step_1"].add(f"{file}!!!{contract}!!!{func_}")
                    meta_data["rules_types_for_step_2"].add(has_property_rules[int_key-1]["name"])
                    prompt = prompt_single_yes_no_question(
                        has_property_rules[int_key-1]["property"][0]+" "+has_property_rules[int_key-1]["property"][1], function_data["source"])
                    try:
                        if ask is None:
                            console.print(rich_utils.make_prompt_panel(function_data["source"], has_property_rules[int_key-1]["property"][0]+" "+has_property_rules[int_key-1]["property"][1], "Single Choice Scenario"))
                        res = query(prompt, "property", rule_id=has_property_rules[int_key-1]["name"])
                        matches = property_answer(res, ask is not None)
                        decision(parsed=matches, outcome="advance_to_confirmation" if matches else "rejected")
                        if matches:
                            meta_data["files_after_step_2"].add(file)
                            meta_data["contracts_after_step_2"].add(f"{file}!!!{contract}")
                            meta_data["functions_after_step_2"].add(f"{file}!!!{contract}!!!{func_}")
                            if "__ONLY_FUNCTION__" not in results:
                                results["__ONLY_FUNCTION__"] = {
                                    "source": function_data["source"], "data": []}
                            results["__ONLY_FUNCTION__"]["data"].append(
                                function_data["data"][int_key-1])
                    except Exception as exc:
                        failed(exc)
    except Exception as exc:
        failed(exc)

    rules_for_caller = list(filter(lambda x: ("function_public" not in x or x["function_public"] == False) and (
        "property" in x) and ("only_this_function" not in x or x["only_this_function"] == False), function_data["data"]))
    # find callers
    callers = cg.get_callers(func_)

    functions_ = set()
    for caller in callers:
        with open(caller[0]) as f:
            detail = cg.get_function_detail(*caller)
            if detail is None:
                continue
            source = f.read().splitlines()

            functions_.add(caller)

    caller_code = {}

    for function_file_pair in sorted(functions_):
        with open(function_file_pair[0]) as f:
            source = f.read().splitlines()
            detail = cg.get_function_detail(*function_file_pair)
            if detail is None:
                continue
            caller_sig = function_file_pair[0]+"!!!"+function_file_pair[1]+"!!!"+function_file_pair[2]
            caller_code[caller_sig] = ("\n".join(source[int(detail['loc']['start'].split(
                ":")[0])-1:int(detail['loc']['end'].split(":")[0])]))

    for caller_key in caller_code:
        meta_data["files_after_filter"].add(caller_key.split("!!!")[0])
        meta_data["contracts_after_filter"].add(f"{caller_key.split('!!!')[0]}!!!{caller_key.split('!!!')[1]}")
        meta_data["functions_after_filter"].add(caller_key)
        caller_c = caller_code[caller_key]
        for rule in filter(lambda x: "property" not in x and ("function_public" not in x or x["function_public"] == False), function_data["data"]):
            if caller_key not in results:
                results[caller_key] = {
                    "source": caller_c+"\n"+function_data["source"], "data": []}
            results[caller_key]["data"].append(
                rule)
        if len(rules_for_caller) != 0:
            prompt = prompt_multiple_choice_scenarios(
                list(map(lambda x: x["property"][0], rules_for_caller)), caller_c+"\n"+function_data["source"])
            try:
                if ask is None:
                    console.print(rich_utils.make_prompt_panel(caller_c+"\n"+function_data["source"], "\n".join(list(map(lambda x: x["property"][0], rules_for_caller))), "Multiple Choice Scenarios"))
                res = query(prompt, "scenario", caller_key, questions={str(i): r["name"] for i, r in enumerate(rules_for_caller, 1)})
                answer = scenario_answers(res, len(rules_for_caller), ask is not None)
                if on_event is not None:
                    decision(parsed={key: property_answer(value, True) for key, value in answer.items()})
            except Exception as exc:
                failed(exc)
                continue
            for key, value in answer.items():
                try:
                    int_key = int(key)
                    if int_key > len(rules_for_caller):
                        continue
                except:
                    logger.error("Wrong format: {}".format(key))
                    continue
                if value.lower().startswith("yes"):
                    meta_data["files_after_step_1"].add(file)
                    meta_data["contracts_after_step_1"].add(f"{file}!!!{contract}")
                    meta_data["functions_after_step_1"].add(f"{file}!!!{contract}!!!{func_}")
                    meta_data["files_after_step_1"].add(caller_key.split("!!!")[0])
                    meta_data["contracts_after_step_1"].add(f"{caller_key.split('!!!')[0]}!!!{caller_key.split('!!!')[1]}")
                    meta_data["functions_after_step_1"].add(caller_key)
                    meta_data["rules_types_for_step_2"].add(rules_for_caller[int_key-1]["name"])
                    prompt = prompt_single_yes_no_question(
                        rules_for_caller[int_key-1]["property"][0]+" "+rules_for_caller[int_key-1]["property"][1], caller_c+"\n"+function_data["source"])
                    try:
                        if ask is None:
                            console.print(rich_utils.make_prompt_panel(caller_c+"\n"+function_data["source"], rules_for_caller[int_key-1]["property"][0]+" "+rules_for_caller[int_key-1]["property"][1], "Single Choice Scenario"))
                        res = query(prompt, "property", caller_key, rule_id=rules_for_caller[int_key-1]["name"])
                        matches = property_answer(res, ask is not None)
                        decision(parsed=matches, outcome="advance_to_confirmation" if matches else "rejected")
                        if matches:
                            meta_data["files_after_step_2"].add(file)
                            meta_data["contracts_after_step_2"].add(f"{file}!!!{contract}")
                            meta_data["functions_after_step_2"].add(f"{file}!!!{contract}!!!{func_}")
                            meta_data["files_after_step_2"].add(caller_key.split("!!!")[0])
                            meta_data["contracts_after_step_2"].add(f"{caller_key.split('!!!')[0]}!!!{caller_key.split('!!!')[1]}")
                            meta_data["functions_after_step_2"].add(caller_key)
                            if caller_key not in results:
                                results[caller_key] = {
                                    "source": caller_c+"\n"+function_data["source"], "data": []}
                            results[caller_key]["data"].append(
                                rules_for_caller[int_key-1])
                    except Exception as exc:
                        failed(exc)

    return results



def static_analysis(sink, source, file, function):
    subprocess.run(["java", "-jar", "jars/SolidityStaticAnalysis-1.0-SNAPSHOT-standalone.jar",
                   file, function, 'dataflow.json'])
    data = json.load(open("dataflow.json"))
    for source_sink in data:
        sink_ = source_sink[0]
        source_ = source_sink[1]

        if source == source_ and sink == sink_:
            return True
    return False


def ask_for_static_multistep(prompts, source, answer_keys, *, ask=ask_with_timeout):
    answer = {}
    for key, prompt in zip(answer_keys, prompts):
        try:
            if ask is ask_with_timeout:
                console.print(rich_utils.make_prompt_panel(source, prompt, "Current Step"))
            res = ask(prompt+"\n"+source)
            # process answer, only keep inline code block
            splited_res = res.split("`")
            code_segs = []
            for i in range(1, len(splited_res), 2):
                for seg in splited_res[i].strip().splitlines():
                    code_segs.append(seg)
            code_segs = list(filter(lambda x: len(x) > 5 and (";" in x or "(" in x), code_segs))
            answer[key] = code_segs
            if len(code_segs) == 0:
                try:
                    splited_res = res.splitlines()
                    for line in splited_res:
                        if line.startswith("- "):
                            code_segs.append(line[2:].strip())
                    code_segs = list(filter(lambda x: len(x) > 5, code_segs))
                except TimeoutError:
                    if ask is not ask_with_timeout:
                        raise
                    logger.error("Timeout when asking function {}".format(source))
                    logger.error(traceback.format_exc())
                except:
                    if ask is not ask_with_timeout:
                        raise
                    logger.error("Error when parsing answer: {}".format(source))
                    logger.error(traceback.format_exc())

                answer[key] = code_segs

                if len(code_segs) == 0:
                    return {x: [] for x in answer_keys}
        except TimeoutError:
            if ask is not ask_with_timeout:
                raise
            logger.error("Timeout when asking function {}".format(source))
            logger.error(traceback.format_exc())
        except:
            if ask is not ask_with_timeout:
                raise
            logger.error("Error when parsing answer: {}".format(source))
            logger.error(traceback.format_exc())
    return answer


def ask_for_static(prompts, source, answer_keys, *, ask=ask_with_timeout):
    res = ask(prompts+"\n"+source)
    # process answer
    answer = split_answer_section(answer_keys, res)
    return answer

class InvalidArgumentResponse(ValueError):
    """The model's argument response does not have the requested JSON shape."""


_ARGUMENT_JSON_RETRIES = 2


def _argument_json(prompt, ask, parse):
    for attempt in range(_ARGUMENT_JSON_RETRIES + 1):
        response = ask(prompt if attempt == 0 else (
            prompt + "\n\nThe preceding answer could not be parsed in the requested JSON format. "
            "Return one JSON object only, with the requested keys and escaped quotes in string values."
        )).strip()
        try:
            fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", response, re.I | re.S)
            payload = (fenced[1] if fenced else response).strip()
            data, end = json.JSONDecoder().raw_decode(payload)
            tail = payload[end:].strip()
            if not isinstance(data, dict) or "{" in tail or (fenced and tail):
                raise InvalidArgumentResponse("expected one JSON object for checker arguments")
            return parse(data)
        except (json.JSONDecodeError, InvalidArgumentResponse) as exc:
            if attempt == _ARGUMENT_JSON_RETRIES:
                raise InvalidArgumentResponse("invalid checker argument JSON after retries") from exc


def ask_for_static_json(prompts, source, answer_keys, *, ask=ask_with_timeout):
    def parse(data):
        if data and not any(key in data for key in answer_keys):
            raise InvalidArgumentResponse("missing checker argument keys")
        answer = {}
        for key in answer_keys:
            choices = data.get(key, {})
            if not isinstance(choices, dict) or any(not isinstance(v, str) for v in choices.values()):
                raise InvalidArgumentResponse("expected a mapping of variable names to descriptions")
            answer[key] = next(iter(choices), None)
        return answer, data

    return _argument_json(prompts + "\n" + source, ask, parse)


def ask_for_static_json_single(prompts, source, answer_key, *, ask=ask_with_timeout):
    def parse(data):
        value = next(iter(data.values()), None)
        if len(data) != 1 or not isinstance(value, str):
            raise InvalidArgumentResponse("expected one string for the checker argument")
        return {answer_key: value}

    return _argument_json(prompts + "\n" + source, ask, parse)


