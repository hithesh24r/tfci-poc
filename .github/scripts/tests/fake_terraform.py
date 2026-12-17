"""Stands in for the terraform binary in the tests. Records every call in FAKE_TF_LOG."""
import json
import os
import sys

args = sys.argv[1:]
with open(os.environ["FAKE_TF_LOG"], "a", encoding="utf-8") as handle:
    handle.write(json.dumps({
        "args": args,
        "cwd": os.getcwd(),
        "files": sorted(os.listdir(".")),
        "TF_LOG": os.environ.get("TF_LOG"),
        "GIT_CONFIG_COUNT": os.environ.get("GIT_CONFIG_COUNT"),
        "GIT_CONFIG_KEY_0": os.environ.get("GIT_CONFIG_KEY_0"),
        "GITHUB_TOKEN": os.environ.get("GITHUB_TOKEN"),
    }) + "\n")

command = args[0]
if command == "plan":
    with open("tfplan.out", "w", encoding="utf-8") as handle:
        handle.write("binary plan with the master password")
    sys.exit(int(os.environ.get("FAKE_TF_PLAN_EXIT", "0")))
if command == "show":
    # FAKE_TF_SHOW_TEXTS holds one text per call, so a test can make the second plan differ.
    texts = json.loads(os.environ.get("FAKE_TF_SHOW_TEXTS", '["No changes."]'))
    counter = os.environ["FAKE_TF_LOG"] + ".shows"
    seen = int(open(counter).read()) if os.path.exists(counter) else 0
    with open(counter, "w") as handle:
        handle.write(str(seen + 1))
    sys.stdout.write(texts[min(seen, len(texts) - 1)])
    sys.exit(0)
sys.exit(int(os.environ.get("FAKE_TF_{}_EXIT".format(command.upper()), "0")))
