"""Safely remove a worker task's worktree (and optionally its branch).

    .venv\\Scripts\\python.exe -m worker.cleanup TASK_ID [--delete-branch]

Use this instead of `git worktree remove`: worktrees may contain junctions to the
main checkout's node_modules/vendor, which git would follow and delete.
"""

import argparse
import json

from worker.tasks import TaskManager

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("task_id")
    ap.add_argument("--delete-branch", action="store_true")
    a = ap.parse_args()
    print(json.dumps(TaskManager().cleanup(a.task_id, a.delete_branch), indent=1))
