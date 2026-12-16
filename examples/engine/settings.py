"""演示用户设置、工作空间覆盖和基于最新版本的重置。"""

from deskweave.domain.settings import Settings
from deskweave.errors import DeskWeaveError

KEY = "runtime.maxQueuedRuns"


def edit(settings, snapshot, update):
    return settings.update(
        {
            "scope": snapshot["scope"],
            "expectedVersion": snapshot["version"],
            "expectedBaseVersion": snapshot["baseVersion"],
            "updates": [update],
        }
    )


def show(snapshot):
    value = snapshot["values"][KEY]
    source = snapshot["sources"][KEY]
    print(f"排队上限 {value}，来源 {source}")


def main():
    settings = Settings("windows")
    user = settings.read("user")
    show(settings.read("workspace"))
    first = edit(settings, user, {"op": "set", "key": KEY, "value": 8})
    show(settings.read("workspace"))

    custom = edit(settings, settings.read("workspace"), {"op": "set", "key": KEY, "value": 4})
    show(custom["snapshot"])
    edit(settings, first["snapshot"], {"op": "set", "key": KEY, "value": 12})

    reset = {"op": "reset", "key": KEY}
    try:
        edit(settings, custom["snapshot"], reset)
    except DeskWeaveError as error:
        if error.code != "SETTINGS_CONFLICT":
            raise
        print("用户设置已更新，原工作空间覆盖仍保留。")
    else:
        raise AssertionError("旧的用户版本不能用于提交。")

    current = settings.read("workspace")
    show(current)
    # The user chooses to inherit the updated value after reviewing it.
    restored = edit(settings, current, reset)
    show(restored["snapshot"])
    assert restored["snapshot"]["values"][KEY] == 12
    assert restored["activation"] == "nextRun"


if __name__ == "__main__":
    main()
