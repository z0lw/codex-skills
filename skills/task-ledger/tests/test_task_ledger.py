import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
SCRIPT = HERE.parent / "scripts" / "task_ledger.py"
HOOK = HERE.parent / "hooks" / "task_context_hook.py"

LEGACY = """---
fileClass: task
type: project
area: 私用
status: next
owner: Codex
priority: normal
next_action: 古い次の一手
codex_thread: codex://threads/aaaa-1111
project: /tmp/ledger-proj
source: Codex
---

- [x] 済んだ工程
- [ ] 残る工程

## 現在の正本

- レポート: x.md
"""


class LedgerTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.vault = Path(self.tmp.name)
        (self.vault / "tasks").mkdir(parents=True)
        self.env = dict(os.environ, TASK_LEDGER_VAULT=str(self.vault),
                        TASK_LEDGER_STATE_DB=str(self.vault / "none.sqlite"), CODEX_SESSION_ID="bbbb-2222")

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, *args, env=None):
        return subprocess.run([sys.executable, str(SCRIPT), *args], env=env or self.env,
                              capture_output=True, text=True)

    def test_new_links_thread_and_refuses_duplicates(self):
        r = self.run_cli("new", "--title", "試験の案件", "--next", "確認: 次の手順を実行する", "--project", "/tmp/ledger-proj")
        self.assertEqual(r.returncode, 0, r.stderr)
        path = next((self.vault / "tasks").glob("*_試験の案件.md"))
        text = path.read_text(encoding="utf-8")
        self.assertIn("owner: Codex", text)
        self.assertIn('next_action: "確認: 次の手順を実行する"', text)
        self.assertIn("codex_thread: codex://threads/bbbb-2222", text)
        self.assertIn('threads: ["bbbb-2222"]', text)
        self.assertIn("## 現在地", text)
        self.assertIn("## 経過", text)
        self.assertEqual(self.run_cli("new", "--title", "別名", "--next", "x").returncode, 3)
        # 保管庫がGit管理なら、書いたノートがコミットされる
        subprocess.run(["git", "init", "-q", str(self.vault)], check=True)
        subprocess.run(["git", "-C", str(self.vault), "-c", "user.name=t", "-c", "user.email=t@example.invalid", "commit", "-q", "--allow-empty", "-m", "init"], check=True)
        env = dict(self.env, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid", GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        self.assertEqual(self.run_cli("update", str(path), "--log", "コミット確認", env=env).returncode, 0)
        log = subprocess.run(["git", "-C", str(self.vault), "log", "--format=%s", "-1"], capture_output=True, text=True).stdout
        self.assertIn("試験の案件を更新", log)
        env = dict(self.env, CODEX_SESSION_ID="cccc-3333")
        self.assertEqual(self.run_cli("new", "--title", "試験の案件", "--next", "x", env=env).returncode, 3)

    def test_update_keeps_legacy_content(self):
        path = self.vault / "tasks/旧案件.md"
        path.write_text(LEGACY, encoding="utf-8")
        r = self.run_cli("update", str(path), "--status", "doing", "--next", "新しい一手",
                         "--decision", "A案を採る。B案は費用が大きい", "--log", "比較を終えた",
                         "--output", "/tmp/ledger-proj/out.md", "--now", "比較が済み、実装待ち")
        self.assertEqual(r.returncode, 0, r.stderr)
        text = path.read_text(encoding="utf-8")
        for kept in ("- [x] 済んだ工程", "- [ ] 残る工程", "## 現在の正本", "- レポート: x.md", "fileClass: task"):
            self.assertIn(kept, text)
        self.assertIn("status: doing", text)
        self.assertIn('threads: ["aaaa-1111", "bbbb-2222"]', text)
        self.assertIn("codex_thread: codex://threads/bbbb-2222", text)
        self.assertLess(text.index("## 現在地"), text.index("- [x] 済んだ工程"))
        self.assertLess(text.index("## 決定"), text.index("## 経過"))
        self.assertRegex(text, r"updated: \d{4}-\d{2}-\d{2}\n")
        # 2回目の更新で重複しない
        self.run_cli("update", str(path), "--log", "二回目")
        text = path.read_text(encoding="utf-8")
        self.assertEqual(text.count("## 経過"), 1)
        self.assertEqual(text.count("bbbb-2222\""), 1)

    def test_context_for_linked_related_and_unrelated(self):
        path = self.vault / "tasks/旧案件.md"
        path.write_text(LEGACY, encoding="utf-8")
        sys.path.insert(0, str(SCRIPT.parent))
        os.environ["TASK_LEDGER_VAULT"] = str(self.vault)
        import importlib
        import task_ledger
        importlib.reload(task_ledger)
        linked = task_ledger.session_context("aaaa-1111", "/elsewhere")
        self.assertIn("旧案件", linked)
        self.assertIn("古い次の一手", linked)
        # 紐づきのない新しいスレッドには何も入れない（関連の判定は依頼文の照合が担う）
        self.assertEqual(task_ledger.session_context("zzzz", "/tmp/ledger-proj/sub"), "")

    def test_match_verification_rejects_unsupported_judgments(self):
        sys.path.insert(0, str(HOOK.parent))
        os.environ["TASK_LEDGER_VAULT"] = str(self.vault)
        import importlib
        import task_ledger
        importlib.reload(task_ledger)
        import task_match_hook as M
        importlib.reload(M)
        path = self.vault / "tasks/povoのリクエスト型CLI.md"
        path.write_text(LEGACY.replace("古い次の一手", "購入確定の直前の金額をCLIで確認する"), encoding="utf-8")
        note = task_ledger.Note(path)
        prompt = "povoのCLIで購入確定の直前の金額を出して"
        good = {"id": "0", "relation": "same", "request_quote": "povoのCLI", "note_quote": "povoのリクエスト型CLI"}
        made_up = {"id": "0", "relation": "same", "request_quote": "楽天モバイル", "note_quote": "povoのリクエスト型CLI"}
        no_overlap = {"id": "0", "relation": "same", "request_quote": "金額を出して", "note_quote": "povoのリクエスト型CLI"}
        bad_id = {"id": "5", "relation": "same", "request_quote": "povoのCLI", "note_quote": "povoのリクエスト型CLI"}
        self.assertEqual(len(M.verified(prompt, [note], [good])), 1)
        for m in (made_up, no_overlap, bad_id):
            self.assertEqual(M.verified(prompt, [note], [m]), [], m)
        self.assertEqual(M.candidates("今日の東京の天気を教えて", [note]), [])
        self.assertEqual([n.path for n in M.candidates(prompt, [note])], [path])

    def test_hook_outputs_valid_json(self):
        path = self.vault / "tasks/旧案件.md"
        path.write_text(LEGACY, encoding="utf-8")
        payload = json.dumps({"session_id": "aaaa-1111", "cwd": "/x", "source": "startup",
                              "hook_event_name": "SessionStart"})
        r = subprocess.run([sys.executable, str(HOOK)], input=payload, env=self.env,
                           capture_output=True, text=True, timeout=10)
        self.assertEqual(r.returncode, 0, r.stderr)
        out = json.loads(r.stdout)
        self.assertEqual(out["hookSpecificOutput"]["hookEventName"], "SessionStart")
        self.assertIn("旧案件", out["hookSpecificOutput"]["additionalContext"])
        bad = subprocess.run([sys.executable, str(HOOK)], input="not json", env=self.env,
                             capture_output=True, text=True, timeout=10)
        self.assertEqual((bad.returncode, bad.stdout), (0, ""))


    def test_hierarchy_progress_and_cycle(self):
        env = dict(self.env)
        env.pop("CODEX_SESSION_ID")
        r = self.run_cli("new", "--title", "研究", "--next", "全体を見直す", "--no-thread", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.run_cli("new", "--title", "熱環境の研究", "--next", "調査を進める", "--parent", "研究", "--no-thread", env=env).returncode, 0)
        for t in ("先行研究の調査", "測定計画の作成"):
            r = self.run_cli("new", "--title", t, "--next", "始める", "--parent", "熱環境の研究", "--tag", "調査", "--no-thread", env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
        r = self.run_cli("update", "先行研究の調査", "--status", "done", "--no-thread", env=env)
        self.assertEqual(r.returncode, 0, r.stderr)
        mid = next((self.vault / "tasks").glob("*_熱環境の研究.md")).read_text(encoding="utf-8")
        top = next((self.vault / "tasks").glob("*_研究.md")).read_text(encoding="utf-8")
        self.assertIn('progress: 1/2', mid)
        self.assertIn("type: project", mid)
        self.assertIn("## 子タスク", mid)
        self.assertRegex(mid, r"- \[x\] \[\[[^]]*先行研究の調査\|先行研究の調査\]\]（完了）")
        self.assertIn('progress: 1/3', top)
        child = next((self.vault / "tasks").glob("*_測定計画の作成.md")).read_text(encoding="utf-8")
        self.assertRegex(child, r'parent: "\[\[\d{4}-\d{2}-\d{2}_熱環境の研究\]\]"')
        self.assertIn('tags: ["調査"]', child)
        tree = self.run_cli("tree", "--all", env=env).stdout
        self.assertRegex(tree, r"- \[進行中\] 研究 進捗 1/3\n")
        self.assertIn("\n  - [進行中] 熱環境の研究 進捗 1/2", tree)
        self.assertIn("\n    - [進行中] 測定計画の作成 #調査", tree)
        # 循環は拒否する
        bad = self.run_cli("update", "研究", "--parent", "測定計画の作成", "--no-thread", env=env)
        self.assertNotEqual(bad.returncode, 0)
        self.assertIn("循環", bad.stderr + bad.stdout)


if __name__ == "__main__":
    unittest.main()

