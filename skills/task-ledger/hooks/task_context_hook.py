#!/usr/bin/env python3
"""SessionStart hook: このスレッドに紐づくタスクノート、または作業フォルダに関係する未完了タスクを文脈へ入れる。

タスク台帳（~/.codex/skills/task-ledger）を読むだけで、書き込みはしない。
読めない時や該当がない時は何も出さず、セッションの開始を止めない。
"""
import json
import os
import sys

SCRIPTS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "scripts")


def main() -> int:
    try:
        data = json.load(sys.stdin)
    except (ValueError, OSError):
        return 0
    if not isinstance(data, dict):
        return 0
    try:
        sys.path.insert(0, SCRIPTS)
        import task_ledger

        text = task_ledger.session_context(
            str(data.get("session_id") or ""), str(data.get("cwd") or ""), str(data.get("source") or "")
        )
    except Exception:  # 台帳の不具合でセッションを止めない
        return 0
    if text:
        print(json.dumps({"hookSpecificOutput": {"hookEventName": "SessionStart", "additionalContext": text}},
                         ensure_ascii=False))
    return 0


if __name__ == "__main__":
    sys.exit(main())

