"""Chinese i18n loader & dynamic task/global config schema introspection for OK-EF (ok-end-field).

Zero-invasion: reads upstream ``i18n/zh_CN/LC_MESSAGES/ok.mo``, ``src/config.py``,
``src/tasks/*/*.py``, and ``src/core/global_config_store.py`` dynamically so upstream
tasks and options automatically appear in Chinese on both the Web Console and HTTP API.
"""

from __future__ import annotations

import ast
import copy
import gettext
import importlib
import json
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

logger = logging.getLogger("headless_cloud.task_catalog")

_FALLBACK_ZH: dict[str, str] = {
    "Daily Task": "日常任务",
    "DailyTask": "日常任务",
    "ActivityRewardTask": "活动奖励",
    "DiagnosisTask": "诊断任务",
    "Exit After Task": "任务完成后退出",
    "Exit the Game and the App after Successfully Executing the Task": "任务成功执行后退出游戏与本程序",
    "_enabled": "启用",
    "valley4": "四号谷地",
    "wuling": "武陵",
    "Basic Options": "基本设置",
    "Game Hotkey Config": "游戏快捷键配置",
    "Battle Config": "全局战斗配置",
    "Ensure Main Once Action Sleep": "基础配置",
    "Zip Line Config": "滑索配置",
    "Email Config": "邮件发送配置",
    "Nav Config": "导航配置",
    "Position Config": "定位配置",
    "onetime": "单次任务",
    "trigger": "触发器任务",
    "No": "否",
    "Yes": "是",
}

_FALLBACK_CONFIG_TASKS: dict[str, list[tuple[str, str]]] = {
    "onetime": [
        ("src.tasks.onetime.DailyTask", "DailyTask"),
        ("src.tasks.onetime.LiaisonGiftTask", "LiaisonGiftTask"),
        ("src.tasks.onetime.BoatOrganizeTask", "BoatOrganizeTask"),
        ("src.tasks.onetime.BoatHarvestTask", "BoatHarvestTask"),
        ("src.tasks.onetime.MailTask", "MailTask"),
        ("src.tasks.onetime.MatrixCleanTask", "MatrixCleanTask"),
        ("src.tasks.onetime.DeliverySendTask", "DeliverySendTask"),
        ("src.tasks.onetime.RegionalBuildTask", "RegionalBuildTask"),
        ("src.tasks.onetime.CraftWeaponTask", "CraftWeaponTask"),
        ("src.tasks.onetime.CreditCollectTask", "CreditCollectTask"),
        ("src.tasks.onetime.CreditShopTask", "CreditShopTask"),
        ("src.tasks.onetime.DailyBattleTask", "DailyBattleTask"),
        ("src.tasks.onetime.DemoBattleTask", "DemoBattleTask"),
        ("src.tasks.onetime.DailyWarEchoTask", "DailyWarEchoTask"),
        ("src.tasks.onetime.ActivityRewardTask", "ActivityRewardTask"),
        ("src.tasks.onetime.DailyRewardTask", "DailyRewardTask"),
        ("src.tasks.onetime.DailyDeliveryTask", "DailyDeliveryTask"),
        ("src.tasks.onetime.HomePointTask", "HomePointTask"),
        ("src.tasks.onetime.FarmRelatedTask", "FarmRelatedTask"),
    ],
    "trigger": [
        ("src.tasks.trigger.AutoCombatTask", "AutoCombatTask"),
        ("src.tasks.trigger.AutoInteractionTask", "AutoInteractionTask"),
        ("src.tasks.trigger.AutoPickTask", "AutoPickTask"),
        ("src.tasks.trigger.ItemNavigatorTask", "ItemNavigatorTask"),
        ("src.tasks.trigger.TemplateMonitorTask", "TemplateMonitorTask"),
    ],
}


class ZhTranslator:
    """Loads ok-end-field's compiled Simplified Chinese gettext catalog (ok.mo) using stdlib only."""

    def __init__(self, repo_root: Path):
        self._catalog: gettext.NullTranslations = gettext.NullTranslations()
        mo_path = repo_root / "i18n" / "zh_CN" / "LC_MESSAGES" / "ok.mo"
        if mo_path.is_file():
            try:
                with mo_path.open("rb") as fp:
                    self._catalog = gettext.GNUTranslations(fp)
            except Exception as e:
                logger.debug("Failed loading %s: %s", mo_path, e)

    def tr(self, text: str) -> str:
        if not text:
            return ""
        val = self._catalog.gettext(text)
        if val and val != text:
            return val
        return _FALLBACK_ZH.get(text, text)


def _safe_literal(node: ast.AST) -> Any:
    try:
        return ast.literal_eval(node)
    except Exception:
        return None


def _is_lock_like(value: Any) -> bool:
    return hasattr(value, "acquire") and hasattr(value, "release") and not isinstance(value, type)


def _json_safe(value: Any) -> Any:
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if callable(value) or _is_lock_like(value):
        return None
    if isinstance(value, (list, tuple)):
        return [_json_safe(v) for v in value]
    if isinstance(value, Mapping):
        return {str(k): _json_safe(v) for k, v in value.items() if not callable(v) and not _is_lock_like(v)}
    return str(value)


def _safe_clone_meta(value: Any, _seen: set[int] | None = None) -> Any:
    """Deep-clone task/global config metadata without crashing on bound methods, locks, or ok.Config objects."""
    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if callable(value) or _is_lock_like(value):
        return None
    if _seen is None:
        _seen = set()
    obj_id = id(value)
    if obj_id in _seen:
        return None
    if isinstance(value, Mapping):
        _seen.add(obj_id)
        try:
            return {k: _safe_clone_meta(v, _seen) for k, v in value.items()}
        finally:
            _seen.discard(obj_id)
    if isinstance(value, list):
        _seen.add(obj_id)
        try:
            return [_safe_clone_meta(v, _seen) for v in value]
        finally:
            _seen.discard(obj_id)
    if isinstance(value, tuple):
        _seen.add(obj_id)
        try:
            return tuple(_safe_clone_meta(v, _seen) for v in value)
        finally:
            _seen.discard(obj_id)
    if isinstance(value, set):
        _seen.add(obj_id)
        try:
            cloned = [_safe_clone_meta(v, _seen) for v in value]
            try:
                return set(cloned)
            except TypeError:
                return cloned
        finally:
            _seen.discard(obj_id)
    try:
        return copy.deepcopy(value)
    except Exception:
        return str(value)


def _parse_task_specs_from_config(repo_root: Path) -> dict[str, list[tuple[str, str]]]:
    cfg_file = repo_root / "src" / "config.py"
    if not cfg_file.is_file():
        return copy.deepcopy(_FALLBACK_CONFIG_TASKS)
    try:
        tree = ast.parse(cfg_file.read_text(encoding="utf-8"))
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "config" and isinstance(node.value, ast.Dict):
                        out: dict[str, list[tuple[str, str]]] = {"onetime": [], "trigger": []}
                        for k_node, v_node in zip(node.value.keys, node.value.values):
                            if not isinstance(k_node, ast.Constant):
                                continue
                            if k_node.value == "onetime_tasks" and isinstance(v_node, ast.List):
                                for elt in v_node.elts:
                                    pair = _safe_literal(elt)
                                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                                        out["onetime"].append((str(pair[0]), str(pair[1])))
                            elif k_node.value == "trigger_tasks" and isinstance(v_node, ast.List):
                                for elt in v_node.elts:
                                    pair = _safe_literal(elt)
                                    if isinstance(pair, (list, tuple)) and len(pair) == 2:
                                        out["trigger"].append((str(pair[0]), str(pair[1])))
                        if out["onetime"] or out["trigger"]:
                            return out
    except Exception as e:
        logger.debug("AST parse of src/config.py failed: %s", e)
    return copy.deepcopy(_FALLBACK_CONFIG_TASKS)


def _infer_field_type(default_val: Any, cfg_type: dict[str, Any] | None) -> str:
    if isinstance(cfg_type, dict):
        t = str(cfg_type.get("type") or "").strip().lower()
        if t in ("drop_down", "dropdown"):
            return "drop_down"
        if t in ("multi_selection", "multiselection"):
            return "multi_selection"
        if t in ("text_edit", "textarea"):
            return "text_edit"
        if t == "list":
            return "list"
        if t == "button":
            return "button"
    if isinstance(default_val, bool):
        return "bool"
    if isinstance(default_val, int):
        return "int"
    if isinstance(default_val, float):
        return "float"
    if isinstance(default_val, list):
        return "list"
    return "str"


_UNRESOLVED = object()


def _eval_ast_compare(left: Any, op: ast.cmpop, right: Any) -> Any:
    if isinstance(op, ast.Eq):
        return left == right
    if isinstance(op, ast.NotEq):
        return left != right
    if isinstance(op, ast.In):
        return left in right if isinstance(right, (list, tuple, set, dict, str)) else _UNRESOLVED
    if isinstance(op, ast.NotIn):
        return left not in right if isinstance(right, (list, tuple, set, dict, str)) else _UNRESOLVED
    return _UNRESOLVED


def _eval_ast_expr(node: ast.AST, env: dict[str, Any], meta: dict[str, Any] | None = None) -> Any:
    """Safely evaluate pure constant/container/comprehension AST expressions using known class/module env."""
    if isinstance(node, ast.Constant):
        return node.value
    if isinstance(node, ast.UnaryOp):
        operand = _eval_ast_expr(node.operand, env, meta)
        if operand is _UNRESOLVED:
            return _UNRESOLVED
        if isinstance(node.op, ast.Not):
            return not operand
        if isinstance(node.op, ast.USub) and isinstance(operand, (int, float)):
            return -operand
        if isinstance(node.op, ast.UAdd) and isinstance(operand, (int, float)):
            return +operand
        return _UNRESOLVED
    if isinstance(node, ast.Name):
        return env.get(node.id, _UNRESOLVED)
    if isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id == "self":
            if meta is not None and node.attr in ("default_config", "config_description", "config_type"):
                return meta[node.attr]
            return env.get(node.attr, _UNRESOLVED)
        return _UNRESOLVED
    if isinstance(node, ast.Subscript):
        container = _eval_ast_expr(node.value, env, meta)
        key = _eval_ast_expr(node.slice, env, meta)
        if container is _UNRESOLVED or key is _UNRESOLVED:
            return _UNRESOLVED
        try:
            return container[key]
        except Exception:
            return _UNRESOLVED
    if isinstance(node, (ast.List, ast.Tuple)):
        items: list[Any] = []
        for elt in node.elts:
            if isinstance(elt, ast.Starred):
                val = _eval_ast_expr(elt.value, env, meta)
                if not isinstance(val, (list, tuple)):
                    return _UNRESOLVED
                items.extend(val)
            else:
                val = _eval_ast_expr(elt, env, meta)
                if val is _UNRESOLVED:
                    return _UNRESOLVED
                items.append(val)
        return list(items) if isinstance(node, ast.List) else tuple(items)
    if isinstance(node, ast.Dict):
        out: dict[Any, Any] = {}
        for kn, vn in zip(node.keys, node.values):
            if kn is None:
                spread = _eval_ast_expr(vn, env, meta)
                if isinstance(spread, dict):
                    out.update(spread)
                continue
            k = _eval_ast_expr(kn, env, meta)
            v = _eval_ast_expr(vn, env, meta)
            if k is not _UNRESOLVED and v is not _UNRESOLVED:
                out[k] = v
        return out
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left = _eval_ast_expr(node.left, env, meta)
        right = _eval_ast_expr(node.right, env, meta)
        if isinstance(left, str) and isinstance(right, str):
            return left + right
        if isinstance(left, list) and isinstance(right, list):
            return left + right
        if isinstance(left, tuple) and isinstance(right, tuple):
            return left + right
        return _UNRESOLVED
    if isinstance(node, ast.BoolOp):
        vals = [_eval_ast_expr(v, env, meta) for v in node.values]
        if any(v is _UNRESOLVED for v in vals):
            return _UNRESOLVED
        if isinstance(node.op, ast.And):
            return all(vals)
        if isinstance(node.op, ast.Or):
            return any(vals)
        return _UNRESOLVED
    if isinstance(node, ast.Compare):
        left = _eval_ast_expr(node.left, env, meta)
        if left is _UNRESOLVED:
            return _UNRESOLVED
        for op, comp in zip(node.ops, node.comparators):
            right = _eval_ast_expr(comp, env, meta)
            if right is _UNRESOLVED:
                return _UNRESOLVED
            res = _eval_ast_compare(left, op, right)
            if res is _UNRESOLVED:
                return _UNRESOLVED
            if not res:
                return False
            left = right
        return True
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and len(node.args) == 1 and not node.keywords:
            arg_val = _eval_ast_expr(node.args[0], env, meta)
            if arg_val is _UNRESOLVED:
                return _UNRESOLVED
            if node.func.id == "list" and isinstance(arg_val, (list, tuple, set, dict)):
                return list(arg_val)
            if node.func.id == "tuple" and isinstance(arg_val, (list, tuple, set, dict)):
                return tuple(arg_val)
        elif (
            isinstance(node.func, ast.Attribute)
            and node.func.attr in ("keys", "values")
            and not node.args
            and not node.keywords
        ):
            target = _eval_ast_expr(node.func.value, env, meta)
            if isinstance(target, dict):
                return list(target.keys()) if node.func.attr == "keys" else list(target.values())
        return _UNRESOLVED
    if isinstance(node, ast.ListComp) and len(node.generators) == 1:
        gen = node.generators[0]
        if isinstance(gen.target, ast.Name):
            iterable = _eval_ast_expr(gen.iter, env, meta)
            if isinstance(iterable, (list, tuple)):
                result: list[Any] = []
                for elem in iterable:
                    sub_env = {**env, gen.target.id: elem}
                    keep = True
                    for cond in gen.ifs:
                        cval = _eval_ast_expr(cond, sub_env, meta)
                        if cval is _UNRESOLVED:
                            return _UNRESOLVED
                        if not cval:
                            keep = False
                            break
                    if keep:
                        ev = _eval_ast_expr(node.elt, sub_env, meta)
                        if ev is _UNRESOLVED:
                            return _UNRESOLVED
                        result.append(ev)
                return result
        return _UNRESOLVED
    if isinstance(node, ast.DictComp) and len(node.generators) == 1:
        gen = node.generators[0]
        if isinstance(gen.target, ast.Name):
            iterable = _eval_ast_expr(gen.iter, env, meta)
            if isinstance(iterable, (list, tuple)):
                dres: dict[Any, Any] = {}
                for elem in iterable:
                    sub_env = {**env, gen.target.id: elem}
                    keep = True
                    for cond in gen.ifs:
                        cval = _eval_ast_expr(cond, sub_env, meta)
                        if cval is _UNRESOLVED:
                            return _UNRESOLVED
                        if not cval:
                            keep = False
                            break
                    if keep:
                        kv = _eval_ast_expr(node.key, sub_env, meta)
                        vv = _eval_ast_expr(node.value, sub_env, meta)
                        if kv is not _UNRESOLVED and vv is not _UNRESOLVED:
                            dres[kv] = vv
                return dres
        return _UNRESOLVED
    return _UNRESOLVED


def _bind_loop_target(target: ast.AST, value: Any, env: dict[str, Any]) -> bool:
    if isinstance(target, ast.Name):
        env[target.id] = value
        return True
    if isinstance(target, (ast.Tuple, ast.List)) and isinstance(value, (tuple, list)) and len(target.elts) == len(value):
        for elt, item in zip(target.elts, value):
            if not _bind_loop_target(elt, item, env):
                return False
        return True
    return False


def _apply_end_command_config(meta: dict[str, Any], kwargs: dict[str, Any]) -> None:
    switch_key = "⭐执行外部命令"
    enable_desc = kwargs.get("enable_description")
    if not isinstance(enable_desc, str) or not enable_desc:
        enable_desc = "是否执行一次外部命令行程序。"
    cmd_desc = kwargs.get("command_description")
    if not isinstance(cmd_desc, str) or not cmd_desc:
        cmd_desc = "需要执行的命令行内容。\n建议：优先绝对路径；路径或参数含空格时按系统 shell 规则加引号。"
    meta["default_config"].update(
        {
            switch_key: False,
            "外部命令": "",
            "外部命令起始于": "",
            "外部命令等待退出": False,
            "外部命令已运行时跳过": False,
            "外部命令执行时机": "任务最后",
        }
    )
    meta["config_description"].update(
        {
            switch_key: enable_desc,
            "外部命令": cmd_desc,
            "外部命令起始于": "可选。设置外部命令的起始目录（工作目录）；留空则使用默认目录。",
            "外部命令等待退出": "开启后等待外部命令执行完成；关闭则后台启动后立即继续。开启此选项可支持多账户模式。",
            "外部命令已运行时跳过": "开启后若检测到目标命令已在运行，将跳过本次启动。",
            "外部命令执行时机": "选择执行时机：任务最开始时最先执行，或任务最后执行。",
        }
    )
    meta["config_type"][switch_key] = {
        "sub_configs": {
            True: [
                "外部命令",
                "外部命令起始于",
                "外部命令等待退出",
                "外部命令已运行时跳过",
                "外部命令执行时机",
            ]
        }
    }
    meta["config_type"]["外部命令执行时机"] = {
        "type": "drop_down",
        "options": ["任务最开始", "任务最后"],
    }


def _exec_init_stmts(stmts: list[ast.stmt], meta: dict[str, Any], env: dict[str, Any]) -> None:
    for stmt in stmts:
        if isinstance(stmt, ast.If):
            # Skip debug-only config keys (e.g. `if self.debug:`)
            if (
                isinstance(stmt.test, ast.Attribute)
                and isinstance(stmt.test.value, ast.Name)
                and stmt.test.value.id == "self"
                and stmt.test.attr == "debug"
            ):
                continue
            continue
        if isinstance(stmt, ast.For):
            iterable = _eval_ast_expr(stmt.iter, env, meta)
            if isinstance(iterable, (list, tuple)):
                for item in iterable:
                    loop_env = dict(env)
                    if _bind_loop_target(stmt.target, item, loop_env):
                        _exec_init_stmts(stmt.body, meta, loop_env)
            continue
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1:
            tgt = stmt.targets[0]
            if isinstance(tgt, ast.Name):
                val = _eval_ast_expr(stmt.value, env, meta)
                if val is not _UNRESOLVED:
                    env[tgt.id] = copy.deepcopy(val) if isinstance(val, (dict, list)) else val
            elif isinstance(tgt, ast.Attribute) and isinstance(tgt.value, ast.Name) and tgt.value.id == "self":
                val = _eval_ast_expr(stmt.value, env, meta)
                if val is _UNRESOLVED:
                    continue
                if tgt.attr in ("name", "description", "group_name"):
                    if isinstance(val, str) and val:
                        meta[tgt.attr] = val
                elif tgt.attr in ("default_config", "config_description", "config_type"):
                    if isinstance(val, dict):
                        if tgt.attr == "default_config" and meta[tgt.attr] and set(meta[tgt.attr]).issubset(set(val)):
                            meta[tgt.attr] = dict(val)
                        else:
                            meta[tgt.attr].update(val)
                else:
                    env[tgt.attr] = val
            elif (
                isinstance(tgt, ast.Subscript)
                and isinstance(tgt.value, ast.Attribute)
                and isinstance(tgt.value.value, ast.Name)
                and tgt.value.value.id == "self"
                and tgt.value.attr in ("default_config", "config_description", "config_type")
            ):
                k = _eval_ast_expr(tgt.slice, env, meta)
                v = _eval_ast_expr(stmt.value, env, meta)
                if isinstance(k, str) and v is not _UNRESOLVED:
                    meta[tgt.value.attr][k] = v
            continue
        if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
            call = stmt.value
            if isinstance(call.func, ast.Attribute):
                # self.default_config.update(...) / self.config_description.update(...) / self.config_type.update(...)
                if (
                    call.func.attr == "update"
                    and isinstance(call.func.value, ast.Attribute)
                    and isinstance(call.func.value.value, ast.Name)
                    and call.func.value.value.id == "self"
                    and call.func.value.attr in ("default_config", "config_description", "config_type")
                    and call.args
                ):
                    arg_val = _eval_ast_expr(call.args[0], env, meta)
                    if isinstance(arg_val, dict):
                        for k, v in arg_val.items():
                            if isinstance(k, str):
                                meta[call.func.value.attr][k] = v
                # local_dict.update(...) (e.g. ordered_config.update(self.default_config))
                elif (
                    call.func.attr == "update"
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id in env
                    and isinstance(env[call.func.value.id], dict)
                    and call.args
                ):
                    arg_val = _eval_ast_expr(call.args[0], env, meta)
                    if isinstance(arg_val, dict):
                        env[call.func.value.id].update(arg_val)
                # self.add_exit_after_config()
                elif (
                    call.func.attr == "add_exit_after_config"
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "self"
                ):
                    meta["default_config"]["Exit After Task"] = False
                    meta["config_description"]["Exit After Task"] = (
                        "Exit the Game and the App after Successfully Executing the Task"
                    )
                # self.add_end_command_config(...)
                elif (
                    call.func.attr == "add_end_command_config"
                    and isinstance(call.func.value, ast.Name)
                    and call.func.value.id == "self"
                ):
                    kw_vals: dict[str, Any] = {}
                    for kw in call.keywords:
                        if kw.arg:
                            v = _eval_ast_expr(kw.value, env, meta)
                            if v is not _UNRESOLVED:
                                kw_vals[kw.arg] = v
                    _apply_end_command_config(meta, kw_vals)


def _introspect_task_ast(repo_root: Path, module_path: str, class_name: str) -> dict[str, Any]:
    rel = Path(*module_path.split(".")).with_suffix(".py")
    src_path = repo_root / rel
    meta: dict[str, Any] = {
        "name": class_name,
        "description": "",
        "group_name": "",
        "default_config": {},
        "config_description": {},
        "config_type": {},
    }
    if not src_path.is_file():
        return meta
    try:
        tree = ast.parse(src_path.read_text(encoding="utf-8"))
        mod_consts: dict[str, Any] = {}
        for node in tree.body:
            if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name) and node.value is not None:
                val = _eval_ast_expr(node.value, mod_consts)
                if val is not _UNRESOLVED:
                    mod_consts[node.target.id] = val
            elif isinstance(node, ast.Assign):
                val = _eval_ast_expr(node.value, mod_consts)
                if val is not _UNRESOLVED:
                    for t in node.targets:
                        if isinstance(t, ast.Name):
                            mod_consts[t.id] = val

        for node in tree.body:
            if isinstance(node, ast.ClassDef) and node.name == class_name:
                # Extract class docstring as fallback description
                doc = ast.get_docstring(node)
                if doc:
                    meta["description"] = doc.splitlines()[0].strip()
                # Collect class-level constants (inheriting module-level constants)
                cls_env: dict[str, Any] = dict(mod_consts)
                for stmt in node.body:
                    if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
                        val = _eval_ast_expr(stmt.value, cls_env)
                        if val is not _UNRESOLVED:
                            cls_env[stmt.target.id] = val
                    elif isinstance(stmt, ast.Assign):
                        val = _eval_ast_expr(stmt.value, cls_env)
                        if val is not _UNRESOLVED:
                            for t in stmt.targets:
                                if isinstance(t, ast.Name):
                                    cls_env[t.id] = val
                # Inspect __init__ sequentially for self.name / default_config / config_description / config_type
                for stmt in node.body:
                    if isinstance(stmt, ast.FunctionDef) and stmt.name == "__init__":
                        _exec_init_stmts(stmt.body, meta, cls_env)
                        break
                break
    except Exception as e:
        logger.debug("AST introspect failed for %s.%s: %s", module_path, class_name, e)
    return meta


class TaskCatalog:
    """Provides Chinese task list, config schemas, and global config read/write for OK-EF."""

    def __init__(self, repo_root: Path, configs_dir: Path):
        self.repo_root = Path(repo_root)
        self.configs_dir = Path(configs_dir)
        self.translator = ZhTranslator(self.repo_root)

    def _tr(self, text: str) -> str:
        return self.translator.tr(text)

    def _task_config_file(self, class_name: str) -> Path:
        return self.configs_dir / f"{class_name}.json"

    def _read_json(self, path: Path) -> dict[str, Any]:
        if not path.is_file():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except Exception:
            return {}

    def _write_json(self, path: Path, data: dict[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")

    def _live_task_map(self, ok_inst: Any) -> dict[str, Any]:
        out: dict[str, Any] = {}
        if ok_inst is None:
            return out
        executor = getattr(ok_inst, "task_executor", None)
        if executor is None:
            return out
        for t in list(getattr(executor, "onetime_tasks", []) or []) + list(getattr(executor, "trigger_tasks", []) or []):
            out[type(t).__name__] = t
        return out

    def list_tasks(self, *, ok_inst: Any = None) -> list[dict[str, Any]]:
        specs = _parse_task_specs_from_config(self.repo_root)
        live = self._live_task_map(ok_inst)
        entries: list[dict[str, Any]] = []
        idx = 0
        for kind in ("onetime", "trigger"):
            for mod_path, cls_name in specs.get(kind, []):
                live_obj = live.get(cls_name)
                if live_obj is not None:
                    raw_name = str(getattr(live_obj, "name", cls_name) or cls_name)
                    raw_desc = str(getattr(live_obj, "description", "") or "")
                    raw_group = str(getattr(live_obj, "group_name", "") or "")
                    default_cfg = dict(getattr(live_obj, "default_config", {}) or {})
                else:
                    ast_meta = _introspect_task_ast(self.repo_root, mod_path, cls_name)
                    raw_name = ast_meta["name"]
                    raw_desc = ast_meta["description"]
                    raw_group = ast_meta["group_name"]
                    default_cfg = dict(ast_meta["default_config"])

                disk_cfg = self._read_json(self._task_config_file(cls_name))
                cfg_count = len(set(default_cfg.keys()) | set(disk_cfg.keys()))
                zh_name = self._tr(raw_name)
                entries.append(
                    {
                        "index": idx,
                        "class_name": cls_name,
                        "module": mod_path,
                        "kind": kind,
                        "kind_zh": self._tr(kind),
                        "name": zh_name,
                        "raw_name": raw_name,
                        "description": self._tr(raw_desc),
                        "group": self._tr(raw_group) if raw_group else ("日常与业务" if kind == "onetime" else "触发器"),
                        "config_count": cfg_count,
                        "has_config": cfg_count > 0,
                        "visible": True,
                    }
                )
                idx += 1
        return entries

    def resolve_task_entry(self, selector: str | int, *, ok_inst: Any = None) -> dict[str, Any]:
        tasks = self.list_tasks(ok_inst=ok_inst)
        if isinstance(selector, int) or (isinstance(selector, str) and selector.isdigit()):
            i = int(selector)
            if 0 <= i < len(tasks):
                return tasks[i]
        needle = str(selector or "").strip().lower()
        for t in tasks:
            if needle in (t["class_name"].lower(), t["name"].lower(), t["raw_name"].lower()):
                return t
        for t in tasks:
            if needle and (needle in t["class_name"].lower() or needle in t["name"].lower()):
                return t
        raise ValueError(f"未找到任务: {selector}")

    def _build_fields(
        self,
        default_cfg: dict[str, Any],
        current_cfg: dict[str, Any],
        cfg_desc: dict[str, Any],
        cfg_type: dict[str, Any],
    ) -> list[dict[str, Any]]:
        fields: list[dict[str, Any]] = []
        all_keys = list(dict.fromkeys(list(default_cfg.keys()) + list(current_cfg.keys())))
        for key in all_keys:
            raw_type = cfg_type.get(key) if isinstance(cfg_type, dict) else None
            default_val = default_cfg.get(key)
            val = current_cfg.get(key, default_val)
            ftype = _infer_field_type(default_val if default_val is not None else val, raw_type)
            if ftype == "button":
                continue
            options: list[dict[str, Any]] = []
            option_labels: dict[str, str] = {}
            raw_opts: list[Any] | None = None
            if isinstance(raw_type, dict):
                if isinstance(raw_type.get("options"), list):
                    raw_opts = raw_type["options"]
                elif isinstance(raw_type.get("options_available"), list):
                    raw_opts = raw_type["options_available"]
            if raw_opts is not None:
                for opt in raw_opts:
                    if isinstance(opt, Mapping):
                        opt_val = opt.get("value", opt.get("key", opt.get("id", "")))
                        raw_lbl = opt.get("label", opt.get("name", opt_val))
                        opt_lbl = self._tr(str(raw_lbl)) if raw_lbl is not None else self._tr(str(opt_val))
                    else:
                        opt_val = opt
                        opt_lbl = self._tr(str(opt))
                    safe_val = _json_safe(opt_val)
                    options.append({"value": safe_val, "label": opt_lbl})
                    option_labels[str(safe_val)] = opt_lbl
            if ftype == "drop_down" and not options:
                ftype = "str"
            elif ftype == "multi_selection" and not options:
                ftype = "list"
            _UI_KIND_MAP = {
                "bool": "boolean",
                "drop_down": "select",
                "multi_selection": "multi_selection",
                "int": "integer",
                "float": "number",
                "list": "list",
                "text_edit": "multiline",
                "str": "text",
            }
            ui_kind = _UI_KIND_MAP.get(ftype, "text")
            field_entry: dict[str, Any] = {
                "key": key,
                "label": self._tr(key),
                "description": self._tr(str(cfg_desc.get(key, "") or "")) if isinstance(cfg_desc, dict) else "",
                "type": ftype,
                "kind": ui_kind,
                "value": _json_safe(val),
                "default": _json_safe(default_val),
                "options": options,
            }
            if option_labels:
                field_entry["option_labels"] = option_labels
            if isinstance(raw_type, dict):
                if "min" in raw_type or "minimum" in raw_type:
                    field_entry["minimum"] = raw_type.get("minimum", raw_type.get("min"))
                if "max" in raw_type or "maximum" in raw_type:
                    field_entry["maximum"] = raw_type.get("maximum", raw_type.get("max"))
                if isinstance(raw_type.get("sub_configs"), dict):
                    field_entry["sub_configs"] = _json_safe(raw_type["sub_configs"])
            fields.append(field_entry)
        return fields

    def get_task_config_detail(self, task_id: str | int, *, ok_inst: Any = None) -> dict[str, Any]:
        entry = self.resolve_task_entry(task_id, ok_inst=ok_inst)
        cls_name = entry["class_name"]
        live = self._live_task_map(ok_inst).get(cls_name)
        if live is not None:
            default_cfg = _safe_clone_meta(getattr(live, "default_config", {}) or {})
            cfg_desc = _safe_clone_meta(getattr(live, "config_description", {}) or {})
            cfg_type = _safe_clone_meta(getattr(live, "config_type", {}) or {})
            live_cfg = _safe_clone_meta(getattr(live, "config", {}) or {})
        else:
            ast_meta = _introspect_task_ast(self.repo_root, entry["module"], cls_name)
            default_cfg = _safe_clone_meta(ast_meta["default_config"])
            cfg_desc = _safe_clone_meta(ast_meta["config_description"])
            cfg_type = _safe_clone_meta(ast_meta["config_type"])
            live_cfg = {}

        disk_cfg = self._read_json(self._task_config_file(cls_name))
        merged = {**(default_cfg if isinstance(default_cfg, dict) else {}), **(live_cfg if isinstance(live_cfg, dict) else {}), **disk_cfg}
        fields = self._build_fields(
            default_cfg if isinstance(default_cfg, dict) else {},
            merged,
            cfg_desc if isinstance(cfg_desc, dict) else {},
            cfg_type if isinstance(cfg_type, dict) else {},
        )
        config_zh = {f["label"]: f["value"] for f in fields}
        return {
            **entry,
            "config": _json_safe(merged),
            "config_zh": config_zh,
            "fields": fields,
        }

    def update_task_config(self, task_id: str | int, patch: dict[str, Any], *, ok_inst: Any = None) -> dict[str, Any]:
        detail = self.get_task_config_detail(task_id, ok_inst=ok_inst)
        cls_name = detail["class_name"]
        label_to_key = {f["label"]: f["key"] for f in detail["fields"]}
        current = dict(detail["config"])
        for k, v in (patch or {}).items():
            real_key = label_to_key.get(k, k)
            current[real_key] = v

        self._write_json(self._task_config_file(cls_name), current)
        live = self._live_task_map(ok_inst).get(cls_name)
        if live is not None and hasattr(live, "config"):
            try:
                for k, v in current.items():
                    live.config[k] = v
            except Exception:
                pass
        return self.get_task_config_detail(cls_name, ok_inst=ok_inst)

    def reset_task_config(self, task_id: str | int, *, ok_inst: Any = None) -> dict[str, Any]:
        detail = self.get_task_config_detail(task_id, ok_inst=ok_inst)
        cls_name = detail["class_name"]
        defaults = {f["key"]: f["default"] for f in detail["fields"] if f["default"] is not None}
        self._write_json(self._task_config_file(cls_name), defaults)
        return self.get_task_config_detail(cls_name, ok_inst=ok_inst)

    def _collect_global_config_defs(self) -> list[dict[str, Any]]:
        defs: list[dict[str, Any]] = []
        # Try importing global config options cleanly (safe after win32_compat Qt stubs)
        try:
            gmod = importlib.import_module("src.core.global_config_store")
            for opt_attr in (
                "key_config_option",
                "battle_config_option",
                "ensure_main_once_action_sleep_option",
                "zip_line_config_option",
            ):
                opt = getattr(gmod, opt_attr, None)
                if opt is not None and hasattr(opt, "name"):
                    defs.append(
                        {
                            "name": str(opt.name),
                            "description": str(getattr(opt, "description", "") or ""),
                            "default_config": _safe_clone_meta(getattr(opt, "default_config", {}) or {}),
                            "config_description": _safe_clone_meta(getattr(opt, "config_description", {}) or {}),
                            "config_type": _safe_clone_meta(getattr(opt, "config_type", {}) or {}),
                        }
                    )
        except Exception as e:
            logger.debug("Global config store introspection fallback: %s", e)

        try:
            emod = importlib.import_module("src.core.email_config")
            opt = getattr(emod, "email_config_option", None)
            if opt is not None and hasattr(opt, "name"):
                defs.append(
                    {
                        "name": str(opt.name),
                        "description": str(getattr(opt, "description", "") or ""),
                        "default_config": dict(getattr(opt, "default_config", {}) or {}),
                        "config_description": dict(getattr(opt, "config_description", {}) or {}),
                        "config_type": dict(getattr(opt, "config_type", {}) or {}),
                    }
                )
        except Exception as e:
            logger.debug("Email config introspection fallback: %s", e)

        if not defs:
            defs.append(
                {
                    "name": "Email Config",
                    "description": "邮件发送配置",
                    "default_config": {"SMTP服务器": "smtp.qq.com", "SMTP端口": 465, "启用SSL": True},
                    "config_description": {},
                    "config_type": {},
                }
            )
        return defs

    def list_global_configs(self, *, ok_inst: Any = None) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for item in self._collect_global_config_defs():
            name = item["name"]
            disk = self._read_json(self.configs_dir / f"{name}.json")
            merged = {**item["default_config"], **disk}
            fields = self._build_fields(item["default_config"], merged, item["config_description"], item["config_type"])
            out.append(
                {
                    "key": name,
                    "name": self._tr(name),
                    "description": self._tr(item["description"]),
                    "config": merged,
                    "fields": fields,
                }
            )
        return out

    def update_global_config(self, name: str, patch: dict[str, Any], *, ok_inst: Any = None) -> dict[str, Any]:
        target = None
        for item in self.list_global_configs(ok_inst=ok_inst):
            if name in (item["key"], item["name"]):
                target = item
                break
        if target is None:
            raise ValueError(f"未找到全局配置: {name}")
        label_to_key = {f["label"]: f["key"] for f in target["fields"]}
        merged = dict(target["config"])
        for k, v in (patch or {}).items():
            merged[label_to_key.get(k, k)] = v
        self._write_json(self.configs_dir / f"{target['key']}.json", merged)
        for item in self.list_global_configs(ok_inst=ok_inst):
            if item["key"] == target["key"]:
                return item
        return target
