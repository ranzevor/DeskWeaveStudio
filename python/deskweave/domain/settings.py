"""In-memory settings for one user and one workspace, without host side effects."""

from __future__ import annotations

from contextlib import contextmanager
from copy import deepcopy
from dataclasses import dataclass, field
from threading import RLock

from deskweave.contracts import method_schema, schema_issues, settings_catalog, validate
from deskweave.errors import DeskWeaveError
from deskweave.json import MAX_SAFE_INTEGER, check_value, json_pointer


def _invalid(path, message: str) -> DeskWeaveError:
    return DeskWeaveError("INVALID_ARGUMENT", message, details={"fieldPath": json_pointer(path)})


def _hotkeys(values: dict, grammar: dict, platform: str, path: tuple) -> dict:
    """Compare all bindings by physical combination, including Win/Meta on Windows."""
    modifiers = {name.lower(): name for name in grammar["modifiers"]}
    primary = {name.lower(): name for name in grammar["primaryKeys"]}
    if platform == "windows":
        modifiers["meta"] = "Win"
    else:
        del modifiers["win"]
    result = {}
    for action, value in values.items():
        parts = [
            part.strip(grammar["trimCharacters"]) for part in value.split(grammar["separator"])
        ]
        location = (*path, action)
        if len(parts) < 2 or not all(part and part.isascii() for part in parts):
            raise _invalid(location, "全局快捷键需要修饰键和主键。")
        key = primary.get(parts[-1].lower())
        selected = {modifiers.get(part.lower()) for part in parts[:-1]}
        if key is None or None in selected:
            raise _invalid(location, "全局快捷键包含当前平台不支持的按键。")
        if len(selected) != len(parts) - 1 or selected.isdisjoint(grammar["requiredAnyModifiers"]):
            raise _invalid(location, "全局快捷键的修饰键重复或缺少必要修饰键。")
        ordered = [name for name in grammar["modifierOrder"] if name in selected]
        binding = grammar["separator"].join([*ordered, key])
        if binding in grammar["reservedByPlatform"][platform]:
            raise _invalid(location, "全局快捷键与系统保留组合冲突。")
        if binding in result.values():
            raise _invalid(location, "全局快捷键与其他功能重复。")
        result[action] = binding
    return result


def validate_workspace_snapshot(snapshot):
    """Check a schema-valid historical response against its own platform and sources."""
    if snapshot["scope"] != "workspace" or "platform" not in snapshot:
        raise _invalid(("scope",), "设置回执必须包含工作空间和原平台。")
    platform = snapshot["platform"]
    catalog = settings_catalog()
    overrides = snapshot["overrides"]
    values = snapshot["values"]
    for spec in catalog["keys"]:
        key = spec["key"]
        source = snapshot["sources"][key]
        default = spec.get("platformDefaults", {}).get(platform, spec["default"])
        if (
            (source == "workspace") != (key in overrides)
            or (source != "default" and source not in spec["scopes"])
            or (source == "user" and snapshot["baseVersion"] == 0)
            or (source == "default" and values[key] != default)
            or (
                source == "workspace" and (values[key] != overrides[key] or not snapshot["version"])
            )
        ):
            raise _invalid(("sources", key), "设置值与来源或版本不一致。")
    hotkeys = values["input.hotkeys"]
    if (
        _hotkeys(hotkeys, catalog["hotkeyGrammar"], platform, ("values", "input.hotkeys"))
        != hotkeys
    ):
        raise _invalid(("values", "input.hotkeys"), "设置回执中的快捷键未经规范化。")
    pending = snapshot["pending"]
    if len(pending) > 1 or any(
        not 1 <= item["savedVersion"] <= snapshot["baseVersion"]
        or snapshot["sources"][item["key"]] != "user"
        for item in pending
    ):
        raise _invalid(("pending",), "等待生效的设置与用户版本不一致。")


@dataclass(frozen=True, slots=True)
class _Layer:
    version: int = 0
    overrides: dict = field(default_factory=dict)
    pending: dict[str, int] = field(default_factory=dict)


class Settings:
    """Resolve and edit isolated layers. No settings are persisted or applied to the desktop."""

    def __init__(self, platform: str, *, workspace=None):
        catalog = settings_catalog()
        self._grammar = catalog["hotkeyGrammar"]
        if type(platform) is not str or platform not in self._grammar["reservedByPlatform"]:
            raise _invalid(("platform",), "设置平台无效。")
        self._platform = platform
        self._keys = {item["key"]: item for item in catalog["keys"]}
        self._defaults = {
            key: spec.get("platformDefaults", {}).get(platform, spec["default"])
            for key, spec in self._keys.items()
        }
        self._defaults["input.hotkeys"] = _hotkeys(
            self._defaults["input.hotkeys"], self._grammar, platform, ("values", "input.hotkeys")
        )
        self._layers = {"user": _Layer(), "workspace": _Layer()}
        if workspace is not None:
            version, overrides = workspace
            self._layers["workspace"] = _Layer(version, deepcopy(overrides))
        self._lock = RLock()
        self._publishing = False

    def _snapshot(self, scope: str, layer: _Layer) -> dict:
        values = self._defaults.copy()
        sources = dict.fromkeys(values, "default")
        user = layer if scope == "user" else self._layers["user"]
        if scope == "workspace":
            values.update(user.overrides)
            sources.update(dict.fromkeys(user.overrides, "user"))
        values.update(layer.overrides)
        sources.update(dict.fromkeys(layer.overrides, scope))
        return {
            "scope": scope,
            "platform": self._platform,
            "version": layer.version,
            "baseVersion": None if scope == "user" else user.version,
            "values": deepcopy(values),
            "overrides": deepcopy(layer.overrides),
            "sources": sources,
            "pending": [
                {"key": key, "activation": "restartAgent", "savedVersion": saved}
                for key, saved in user.pending.items()
            ],
        }

    def read(self, scope: str) -> dict:
        if type(scope) is not str or scope not in self._layers:
            raise _invalid(("scope",), "设置作用域无效。")
        with self._lock:
            return self._snapshot(scope, self._layers[scope])

    def _batch_error(self, params, path: tuple) -> DeskWeaveError:
        # The wire contract discriminates operations with oneOf. Report the
        # offending field of the selected key rather than the whole operation.
        if len(path) < 2 or path[0] != "updates":
            return _invalid(path, "设置批次的参数不符合要求。")
        row = params["updates"][path[1]]
        if type(row) is not dict:
            return _invalid(path, "设置修改必须是对象。")
        key = row.get("key")
        prefix = path[:2]
        if type(key) is not str or key not in self._keys:
            return _invalid((*prefix, "key"), "设置键未登记。")
        spec = self._keys[key]
        label = spec["label"]
        if params.get("scope") not in spec["scopes"]:
            return _invalid((*prefix, "key"), f"{label}不允许在当前作用域修改。")
        if row.get("op") not in ("set", "reset"):
            return _invalid((*prefix, "op"), f"{label}的修改方式无效。")
        expected = {"op", "key"}
        if row["op"] == "set":
            expected.add("value")
            value_path = (*prefix, "value")
            if "value" not in row:
                return _invalid(value_path, f"未提供{label}的值。")
            ref = "urn:deskweave:settings:1#/$defs/values/properties/" + key
            issue = next(schema_issues(ref, row["value"]), None)
            if issue:
                return _invalid((*value_path, *issue[0]), f"{label}的值不符合要求。")
        for name in row:
            if name not in expected:
                return _invalid((*prefix, name), f"{label}的修改包含多余字段。")
        return _invalid((*prefix, "key"), f"{label}不支持通过此批次修改。")

    def _unique_updates(self, updates):
        seen = set()
        for index, row in enumerate(updates):
            key = row["key"]
            if key in seen:
                label = self._keys[key]["label"]
                raise _invalid(("updates", index, "key"), f"{label}在本批设置中重复。")
            seen.add(key)
            yield index, row

    def check_unique_updates(self, updates):
        """Reject repeated keys in a schema-validated batch."""
        for _ in self._unique_updates(updates):
            pass

    def _prepare(self, params: dict) -> dict:
        try:
            check_value(params)
        except DeskWeaveError as error:
            # Direct callers can supply non-JSON numbers or text. Locate the
            # offending setting without putting its value in the diagnostic.
            if error.code == "INVALID_ARGUMENT" and type(params) is dict:
                for name in ("scope", "expectedVersion", "expectedBaseVersion"):
                    try:
                        check_value(params.get(name))
                    except DeskWeaveError as cause:
                        raise _invalid((name,), cause.message) from cause
                rows = params.get("updates")
                if type(rows) is list:
                    for index, row in enumerate(rows):
                        if type(row) is not dict:
                            continue
                        try:
                            check_value(row.get("value"))
                        except DeskWeaveError as cause:
                            key = row.get("key")
                            spec = self._keys.get(key) if type(key) is str else None
                            label = spec["label"] if spec else "设置"
                            raise _invalid(
                                ("updates", index, "value"), f"{label}的值无效。"
                            ) from cause
            raise
        batch = deepcopy(params)
        issue = next(schema_issues(method_schema("settings.update", "params"), batch), None)
        if issue:
            raise self._batch_error(batch, issue[0])
        for index, row in self._unique_updates(batch["updates"]):
            key = row["key"]
            if row["op"] == "set" and key == "input.hotkeys":
                row["value"] = _hotkeys(
                    row["value"], self._grammar, self._platform, ("updates", index, "value")
                )
        return batch

    def update(self, params: dict) -> dict:
        """Apply an in-memory edit without a persistence step."""
        with self.staged(params) as result:
            return result

    @contextmanager
    def staged(self, params, *, persisted=None):
        """Keep both versions stable and publish only after the caller commits."""
        batch = self._prepare(params)
        scope = batch["scope"]
        with self._lock:
            if self._publishing:
                raise DeskWeaveError("RESOURCE_DENIED", "不能在提交设置期间再次修改设置。")
            current = self._layers[scope]
            base = self._layers["user"].version if scope == "workspace" else None
            if batch["expectedVersion"] != current.version or batch["expectedBaseVersion"] != base:
                raise DeskWeaveError(
                    "SETTINGS_CONFLICT",
                    "设置或继承来源已改变，请重新读取并核对。",
                    retry="afterQuery",
                    details={"currentVersion": current.version, "currentBaseVersion": base},
                )
            layer, changes = self._apply(current, batch["updates"], persisted)
            kinds = {item["activation"] for item in changes if item["changed"]}
            result = {
                "snapshot": self._snapshot(scope, layer),
                "changes": changes,
                "activation": "mixed" if len(kinds) > 1 else next(iter(kinds), "immediate"),
            }
            validate(method_schema("settings.update", "result"), result)
            # Authorization callbacks may read the last committed snapshot
            # on this thread. They must not replace either layer mid-commit.
            self._publishing = True
            try:
                yield result
            finally:
                self._publishing = False
            self._layers[scope] = layer

    def reconcile(self, version, overrides, keys):
        """Publish confirmed keys from the current table, retaining unrelated host edits."""
        with self._lock:
            values = self._layers["workspace"].overrides.copy()
            for key in keys:
                if key in overrides:
                    values[key] = overrides[key]
                else:
                    values.pop(key, None)
            self._layers["workspace"] = _Layer(version, values)

    def _apply(self, current: _Layer, updates: list, persisted) -> tuple[_Layer, list]:
        overrides = current.overrides.copy()
        pending = current.pending.copy()
        changes = []
        for row in updates:
            key = row["key"]
            activation = self._keys[key]["activation"]
            if row["op"] == "reset":
                changed = key in overrides or (persisted is not None and key in persisted)
                overrides.pop(key, None)
            else:
                changed = key not in overrides or overrides[key] != row["value"]
                if persisted is not None:
                    changed = changed or key not in persisted or persisted[key] != row["value"]
                overrides[key] = row["value"]
            changes.append({"key": key, "activation": activation, "changed": changed})
            if changed and activation == "restartAgent":
                # Only user settings can require an Agent restart. This instance
                # starts with platform defaults and never restarts the Agent.
                if overrides.get(key, self._defaults[key]) == self._defaults[key]:
                    pending.pop(key, None)
                else:
                    pending[key] = current.version + 1
        if not any(item["changed"] for item in changes):
            return current, changes
        if current.version == MAX_SAFE_INTEGER:
            raise DeskWeaveError("LIMIT_EXCEEDED", "设置版本已达到上限。")
        return _Layer(current.version + 1, overrides, pending), changes
