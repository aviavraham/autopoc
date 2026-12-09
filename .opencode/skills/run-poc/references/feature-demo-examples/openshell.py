"""Run from the AutoPoC use-case recorder against the tested OpenShell gateway."""

import os
from uuid import uuid4


def run(terminal):
    namespace = os.environ["AUTOPOC_FEATURE_NAMESPACE"]
    sandbox = f"recording-{uuid4().hex[:8]}"
    terminal.chapter("sandbox")
    terminal.cli(["openshell", "status"], expected="Connected")
    try:
        terminal.cli(
            [
                "openshell",
                "sandbox",
                "create",
                "--name",
                sandbox,
                "--detach",
                "--no-keep",
                "--",
                "/bin/sleep",
                "150",
            ],
            expected=sandbox,
        )
        terminal.cli(["openshell", "sandbox", "list"], expected=sandbox)
        terminal.cli(
            ["oc", "-n", namespace, "get", "pod", f"default--{sandbox}"], expected="Running"
        )
        terminal.chapter("non-root")
        command = ["openshell", "sandbox", "exec", sandbox, "--"]
        user_id = terminal.cli([*command, "id", "-u"]).strip()
        if not user_id.isdecimal() or int(user_id) == 0:
            raise RuntimeError("Expected a non-root sandbox user")
        terminal.chapter("workspace")
        terminal.cli([*command, "sh", "-c", "echo OpenShell-CLI-demo > /sandbox/result.txt"])
        terminal.cli([*command, "cat", "/sandbox/result.txt"], expected="OpenShell-CLI-demo")
    finally:
        try:
            terminal.cli(["openshell", "sandbox", "delete", sandbox], expected=sandbox)
        except ValueError:
            # The gateway also expires this sandbox when its detached command ends.
            pass
