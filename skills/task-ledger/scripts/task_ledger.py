#!/usr/bin/env python3
"""Codexの作業を、ObsidianのタスクノートでまとめるCLI（タスク台帳）。

1案件を1ノートにし、関係するスレッド、状態、次の行動、現在地、決定、経過、成果物を残す。
Codex専用のObsidian保管庫（既定は ~/Codexタスク。環境変数 TASK_LEDGER_VAULT で変える）の tasks/ に置き、ホーム.base で一覧する。

  new      タスクノートを作る。同じスレッドか同じ題名のノートがあれば作らずに返す
  update   状態・次の行動・現在地・決定・経過・成果物・スレッドを更新する
  find     スレッド、作業フォルダ、語でノートを探す
  list     未完了タスクを状態ごとに表示する
  tree     親子関係（プロジェクト > 中くらいの案件 > タスク …）を進捗つきで表示する
  show     1件のノートを、本文全体を読まずに要点だけ表示する
  context  SessionStart hook 向けの文脈を出す
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import sqlite3
import sys
import subprocess
import tempfile
from pathlib import Path

VAULT = Path(os.environ.get("TASK_LEDGER_VAULT", str(Path.home() / "Codexタスク")))
TASK_DIR = "tasks"
AREAS = tuple(a for a in os.environ.get("TASK_LEDGER_AREAS", "私用,仕事").split(",") if a)
STATE_DB = Path(os.environ.get("TASK_LEDGER_STATE_DB", str(Path.home() / ".codex" / "state_5.sqlite")))
THREAD_URL = "codex://threads/"
STATUS_LABELS = {
    "doing": "進行中", "waiting": "待ち", "next": "次にやる",
    "todo": "未着手", "someday": "いつか", "done": "完了",
}
OPEN_STATUSES = ("doing", "waiting", "next", "todo")
STALE_DAYS = 14
KEY_LINE = re.compile(r"^([A-Za-z_][\w-]*):(.*)$")


def today() -> str:
    return dt.date.today().isoformat()


# ---------- frontmatter ----------

def scalar(raw: str) -> str:
    s = raw.strip()
    if s.startswith('"'):
        try:
            return str(json.loads(s))
        except ValueError:
            return s.strip('"')
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    return s


def needs_quote(s: str) -> bool:
    return bool(
        s != s.strip()
        or re.search(r":(\s|$)|\s#", s)
        or re.match(r"[\[\]{}#&*!|>'\"%@`,?]|- ", s)
        or s.lower() in {"true", "false", "null", "yes", "no", "on", "off", "~"}
        or re.fullmatch(r"[-+]?[0-9][0-9_.,:]*", s)
    )


def fmt_value(value, plain: bool = False) -> str:
    if isinstance(value, (list, tuple)):
        return json.dumps([str(v) for v in value], ensure_ascii=False)
    s = str(value)
    if not s or plain or not needs_quote(s):
        return s
    return json.dumps(s, ensure_ascii=False)


class Note:
    def __init__(self, path: Path):
        self.path = path
        self.loaded_mtime = dt.date.fromtimestamp(path.stat().st_mtime).isoformat()
        text = path.read_text(encoding="utf-8")
        self.entries: list[list] = []
        self.has_frontmatter = False
        body = text
        if text.startswith("---\n") or text.startswith("---\r\n"):
            start = text.index("\n") + 1
            m = re.search(r"^---[ \t]*\r?$", text[start:], re.M)
            if m:
                self.has_frontmatter = True
                fm = text[start:start + m.start()]
                body = text[start + m.end():]
                if body.startswith("\r\n"):
                    body = body[2:]
                elif body.startswith("\n"):
                    body = body[1:]
                if fm.endswith("\n"):
                    fm = fm[:-1]
                for line in fm.split("\n") if fm else []:
                    km = KEY_LINE.match(line)
                    if km:
                        self.entries.append([km.group(1), [line]])
                    elif self.entries:
                        self.entries[-1][1].append(line)
                    else:
                        self.entries.append([None, [line]])
        self.body = body

    # -- fields
    def get(self, key: str, default=""):
        for k, lines in self.entries:
            if k == key:
                first = lines[0].split(":", 1)[1].strip()
                rest = [l for l in lines[1:] if l.strip()]
                if not first and rest and all(re.match(r"^\s*-\s", l) for l in rest):
                    return [scalar(re.sub(r"^\s*-\s*", "", l)) for l in rest]
                if first.startswith("["):
                    try:
                        return [str(v) for v in json.loads(first)]
                    except ValueError:
                        return [scalar(x) for x in first.strip("[]").split(",") if x.strip()]
                return scalar(first)
        return default

    def set(self, key: str, value, plain: bool = False):
        line = f"{key}: {fmt_value(value, plain)}".rstrip()
        for entry in self.entries:
            if entry[0] == key:
                entry[1] = [line]
                return
        self.entries.append([key, [line]])

    def get_list(self, key: str) -> list[str]:
        v = self.get(key, [])
        if isinstance(v, list):
            return [x for x in v if x]
        return [v] if v else []

    # -- derived
    @property
    def title(self) -> str:
        return re.sub(r"^\d{4}-\d{2}-\d{2}_", "", self.path.stem)

    @property
    def status(self) -> str:
        return str(self.get("status") or "todo")

    @property
    def updated(self) -> str:
        v = self.get("updated")
        if isinstance(v, str) and re.fullmatch(r"\d{4}-\d{2}-\d{2}", v):
            return v
        return dt.date.fromtimestamp(self.path.stat().st_mtime).isoformat()

    def threads(self) -> list[str]:
        ids = [strip_thread(t) for t in self.get_list("threads")]
        main = strip_thread(str(self.get("codex_thread") or ""))
        if main and main not in ids:
            ids.append(main)
        return [i for i in ids if i]

    def is_stale(self) -> bool:
        if self.status not in ("doing", "waiting", "next"):
            return False
        try:
            age = (dt.date.today() - dt.date.fromisoformat(self.updated)).days
        except ValueError:
            return False
        return age > STALE_DAYS

    # -- body sections
    def _find(self, lines: list[str], name: str):
        for i, line in enumerate(lines):
            if line.strip() == f"## {name}":
                j = i + 1
                while j < len(lines) and not lines[j].startswith("## "):
                    j += 1
                return i, j
        return None

    def section_lines(self, name: str) -> list[str]:
        lines = self.body.split("\n")
        r = self._find(lines, name)
        if not r:
            return []
        return [l for l in lines[r[0] + 1:r[1]] if l.strip()]

    def set_section(self, name: str, text: str):
        lines = self.body.split("\n")
        block = [f"## {name}", "", *text.strip().split("\n"), ""]
        r = self._find(lines, name)
        if r:
            lines[r[0]:r[1]] = block
        else:
            while lines and not lines[0].strip():
                lines.pop(0)
            lines = block + lines
        self.body = "\n".join(lines)

    def replace_section_at_end(self, name: str, text: str):
        """節を置き換える。なければ本文の末尾に足す（子タスク一覧など、生成する節に使う）。"""
        lines = self.body.split("\n")
        r = self._find(lines, name)
        block = [f"## {name}", "", *text.strip().split("\n"), ""]
        if r:
            lines[r[0]:r[1]] = block
        else:
            while lines and not lines[-1].strip():
                lines.pop()
            lines += ([""] if lines else []) + block
        self.body = "\n".join(lines)

    def append_item(self, name: str, item: str, before: str | None = None):
        lines = self.body.split("\n")
        r = self._find(lines, name)
        if r:
            i, j = r
            k = j
            while k > i + 1 and not lines[k - 1].strip():
                k -= 1
            insert = [item] if k > i + 1 else ["", item]
            lines[k:k] = insert
            after = k + len(insert)
            if after < len(lines) and lines[after].startswith("## "):
                lines[after:after] = [""]
        else:
            block = [f"## {name}", "", item, ""]
            anchor = self._find(lines, before) if before else None
            if anchor:
                lines[anchor[0]:anchor[0]] = block
            else:
                while lines and not lines[-1].strip():
                    lines.pop()
                lines += ([""] if lines else []) + block
        self.body = "\n".join(lines)

    def render(self) -> str:
        body = re.sub(r"\n{3,}", "\n\n", self.body).strip("\n") + "\n"
        if not self.has_frontmatter and not self.entries:
            return body
        fm = "\n".join(line for _, lines in self.entries for line in lines)
        return f"---\n{fm}\n---\n\n{body}"

    def save(self, message: str = ""):
        data = self.render()
        fd, tmp = tempfile.mkstemp(dir=str(self.path.parent), prefix=".task-ledger-", suffix=".md")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(data)
            os.replace(tmp, self.path)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
        commit(self.path, message or f"{self.title}を更新")

    def frontmatter_problems(self) -> list[str]:
        """YAMLとして読めなくなる、引用符のない値を探す（Obsidianの一覧から消える原因）。"""
        bad = []
        for key, lines in self.entries:
            if not key or len(lines) != 1:
                continue
            raw = lines[0].split(":", 1)[1].strip()
            if raw and raw[0] not in "\"'[" and re.search(r":(\s|$)|\s#", raw):
                bad.append(key)
        return bad

    def summary(self) -> dict:
        return {
            "path": str(self.path), "title": self.title, "area": self.get("area"),
            "status": self.status, "next_action": self.get("next_action"),
            "updated": self.updated, "project": self.get("project"),
            "threads": self.threads(), "stale": self.is_stale(),
            "parent": link_target(str(self.get("parent") or "")), "progress": self.get("progress"),
            "tags": self.get_list("tags"),
        }


def strip_thread(value: str) -> str:
    value = (value or "").strip()
    return value[len(THREAD_URL):] if value.startswith(THREAD_URL) else value


def commit(path: Path, message: str):
    """保管庫がGitで管理されていれば、書いたノートだけをコミットする。失敗しても記録は残す。"""
    if not (VAULT / ".git").exists():
        return
    try:
        subprocess.run(["git", "-C", str(VAULT), "add", "--", str(path)], capture_output=True, timeout=10)
        subprocess.run(["git", "-C", str(VAULT), "commit", "-q", "-m", message, "--", str(path)],
                       capture_output=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        pass


def link_target(value: str) -> str:
    """[[ノート名|表示名]] からノート名を取り出す。"""
    m = re.search(r"\[\[([^\]|#]+)", value or "")
    return (m.group(1) if m else (value or "")).strip()


def index_notes(notes: list[Note]) -> dict[str, Note]:
    return {n.path.stem: n for n in notes}


def parent_note(note: Note, index: dict[str, Note]):
    target = link_target(str(note.get("parent") or ""))
    return index.get(target) if target else None


def children_of(note: Note, notes: list[Note], index: dict[str, Note]) -> list[Note]:
    return [n for n in notes if (p := parent_note(n, index)) is not None and p.path == note.path]


def descendants_of(note: Note, notes: list[Note], index: dict[str, Note], seen=None) -> list[Note]:
    seen = seen or {note.path}
    out = []
    for child in children_of(note, notes, index):
        if child.path in seen:
            continue
        seen.add(child.path)
        out.append(child)
        out += descendants_of(child, notes, index, seen)
    return out


def ancestors_of(note: Note, index: dict[str, Note]) -> list[Note]:
    out, seen, cur = [], {note.path}, note
    while (p := parent_note(cur, index)) is not None and p.path not in seen:
        out.append(p)
        seen.add(p.path)
        cur = p
    return out


def breadcrumb(note: Note, index: dict[str, Note]) -> str:
    chain = [a.title for a in reversed(ancestors_of(note, index))] + [note.title]
    return " > ".join(chain)


def refresh_ancestors(note_path: Path):
    """子の変化を、すべての祖先の進捗（progress）と「子タスク」節へ反映する。"""
    notes = all_notes()
    index = index_notes(notes)
    me = index.get(note_path.stem)
    if not me:
        return
    for anc in ancestors_of(me, index):
        desc = descendants_of(anc, notes, index)
        done = sum(1 for d in desc if d.status == "done")
        anc.set("progress", f"{done}/{len(desc)}")
        anc.set("type", "project")
        rows = []
        for child in sorted(children_of(anc, notes, index), key=lambda c: (c.status == "done", c.path.stem)):
            box = "x" if child.status == "done" else " "
            label = STATUS_LABELS.get(child.status, child.status)
            prog = f"、進捗 {child.get('progress')}" if child.get("progress") else ""
            nxt = str(child.get("next_action") or "")
            nxt = f" 次: {nxt[:80]}{'…' if len(nxt) > 80 else ''}" if nxt and child.status != "done" else ""
            rows.append(f"- [{box}] [[{child.path.stem}|{child.title}]]（{label}{prog}）{nxt}")
        anc.replace_section_at_end("子タスク", "\n".join(rows) or "（なし）")
        anc.save(f"{anc.title}の子タスクと進捗を更新")
        notes = all_notes()
        index = index_notes(notes)


def refresh_children_section(parent_path: Path):
    """子が抜けた元の親と、その祖先の進捗を直す。"""
    notes = all_notes()
    index = index_notes(notes)
    p = index.get(parent_path.stem)
    if not p:
        return
    kids = children_of(p, notes, index)
    if kids:
        refresh_ancestors(kids[0].path)
        return
    p.set("progress", "0/0")
    p.replace_section_at_end("子タスク", "（なし）")
    p.save(f"{p.title}の子タスクと進捗を更新")
    refresh_ancestors(p.path)


def set_parent(note: Note, target: str):
    notes = all_notes()
    index = index_notes(notes)
    parent = resolve(target, "")
    if parent.path == note.path:
        raise SystemExit("自分自身を親にはできません")
    if any(a.path == note.path for a in ancestors_of(parent, index)):
        raise SystemExit(f"親子関係が循環します: {parent.title} は {note.title} の子孫です")
    note.set("parent", f"[[{parent.path.stem}]]")


def all_notes() -> list[Note]:
    notes = []
    root = VAULT / TASK_DIR
    if not root.is_dir():
        return notes
    for path in sorted(root.rglob("*.md")):
        if any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        try:
            notes.append(Note(path))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
    return notes


def thread_title(thread_id: str) -> str:
    try:
        con = sqlite3.connect(f"file:{STATE_DB}?mode=ro", uri=True, timeout=1)
        try:
            row = con.execute("select coalesce(nullif(name,''), title) from threads where id=?", (thread_id,)).fetchone()
        finally:
            con.close()
    except sqlite3.Error:
        return ""
    title = (row[0] if row else "") or ""
    title = re.sub(r"\s+", " ", title).strip()
    return title[:40] + ("…" if len(title) > 40 else "")


def thread_link(thread_id: str) -> str:
    label = thread_title(thread_id) or "スレッド"
    label = label.replace("[", "［").replace("]", "］")
    return f"[{label}]({THREAD_URL}{thread_id})"


def current_thread(args) -> str:
    if getattr(args, "no_thread", False):
        return ""
    return strip_thread(getattr(args, "thread", None) or os.environ.get("CODEX_SESSION_ID", ""))


def norm_title(s: str) -> str:
    return re.sub(r"[\s_・\-（）()「」]", "", re.sub(r"^\d{4}-\d{2}-\d{2}_", "", s)).lower()


def is_under(path: str, root: str) -> bool:
    if not path or not root:
        return False
    path = os.path.realpath(os.path.expanduser(path)).rstrip("/")
    root = os.path.realpath(os.path.expanduser(root)).rstrip("/")
    return path == root or path.startswith(root + "/")


def resolve(target: str | None, thread: str) -> Note:
    notes = all_notes()
    if target:
        p = Path(target).expanduser()
        if p.is_file():
            return Note(p)
        exact = [n for n in notes if norm_title(target) and norm_title(target) == norm_title(n.title)]
        if len(exact) == 1:
            return exact[0]
        hits = [n for n in notes if norm_title(target) and norm_title(target) in norm_title(n.title)]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise SystemExit("候補が複数あります。パスで指定してください:\n" + "\n".join(str(n.path) for n in hits))
        raise SystemExit(f"タスクノートが見つかりません: {target}")
    if thread:
        hits = [n for n in notes if thread in n.threads()]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise SystemExit("このスレッドに複数のノートが紐づいています。パスで指定してください:\n" + "\n".join(str(n.path) for n in hits))
    raise SystemExit("更新するノートを指定してください（パスか題名、またはノートに紐づいたスレッドで実行）")


def link_thread(note: Note, thread: str):
    if not thread:
        return
    ids = [strip_thread(t) for t in note.get_list("threads")]
    main = strip_thread(str(note.get("codex_thread") or ""))
    if main and main not in ids:
        ids.insert(0, main)
    if thread not in ids:
        ids.append(thread)
    note.set("threads", ids)
    note.set("codex_thread", THREAD_URL + thread)


def apply_changes(note: Note, args, thread: str):
    if getattr(args, "status", None):
        note.set("status", args.status)
    if getattr(args, "next", None):
        note.set("next_action", args.next)
    if getattr(args, "project", None):
        note.set("project", str(Path(args.project).expanduser()))
    if getattr(args, "priority", None):
        note.set("priority", args.priority)
    for out in getattr(args, "output", None) or []:
        outs = note.get_list("outputs")
        value = str(Path(out).expanduser()) if out.startswith(("/", "~")) else out
        if value not in outs:
            outs.append(value)
        note.set("outputs", outs)
    link_thread(note, thread)
    if getattr(args, "parent", None):
        set_parent(note, args.parent)
    for tag in getattr(args, "tag", None) or []:
        tags = note.get_list("tags")
        if tag not in tags:
            tags.append(tag)
        note.set("tags", tags)
    if getattr(args, "now", None):
        note.set_section("現在地", args.now)
    for decision in getattr(args, "decision", None) or []:
        note.append_item("決定", f"- {today()} {decision.strip()}", before="経過")
    for log in getattr(args, "log", None) or []:
        suffix = f"（{thread_link(thread)}）" if thread else ""
        note.append_item("経過", f"- {today()} {log.strip()}{suffix}")
    content = any(getattr(args, k, None) for k in ("status", "next", "project", "priority", "output", "now", "decision", "log"))
    if content:
        note.set("updated", today(), plain=True)
    elif not note.get("updated"):
        note.set("updated", note.loaded_mtime, plain=True)


# ---------- commands ----------

def cmd_new(args) -> int:
    thread = current_thread(args)
    notes = all_notes()
    parent_path = None
    if args.parent:
        try:
            parent_path = resolve(args.parent, "").path
        except SystemExit:
            parent_path = None
    # 親を明示した子タスクは意図して作るので、同じスレッドに紐づくノートがあっても作る
    dup = [] if parent_path else [n for n in notes if thread and thread in n.threads()]
    dup += [n for n in notes if n not in dup and norm_title(n.title) == norm_title(args.title)]
    if dup:
        print("既存のタスクノートがあります。新しく作らず、こちらを update してください:")
        for n in dup:
            print(f"- {n.path}（{STATUS_LABELS.get(n.status, n.status)}）")
        return 3
    folder = VAULT / TASK_DIR
    folder.mkdir(parents=True, exist_ok=True)
    safe = re.sub(r"[/:\\\n\r\t]", "・", args.title.strip())
    path = folder / f"{today()}_{safe}.md"
    if path.exists():
        print(f"同名のファイルがあります: {path}")
        return 3
    path.write_text("---\n---\n", encoding="utf-8")
    note = Note(path)
    for key, value in (("fileClass", "task"), ("type", args.type), ("area", args.area),
                       ("status", args.status), ("owner", "Codex"), ("priority", args.priority),
                       ("next_action", args.next)):
        note.set(key, value)
    if thread:
        note.set("codex_thread", THREAD_URL + thread)
    if args.project:
        note.set("project", str(Path(args.project).expanduser()))
    note.set("source", "Codex")
    args.log = args.log or ["タスクノートを作成"]
    args.next = None
    args.status = None
    args.project = None
    args.priority = None
    if not args.now:
        args.now = args.title
    apply_changes(note, args, thread)
    note.save(f"{note.title}を作成")
    refresh_ancestors(path)
    print(f"作成しました: {path}")
    return 0


def cmd_update(args) -> int:
    thread = current_thread(args)
    note = resolve(args.target, thread)
    old_parent = parent_note(note, index_notes(all_notes()))
    apply_changes(note, args, thread)
    note.save()
    refresh_ancestors(note.path)
    if old_parent is not None and link_target(str(note.get("parent") or "")) != old_parent.path.stem:
        refresh_children_section(old_parent.path)
    s = note.summary()
    print(f"更新しました: {note.path}\n状態: {STATUS_LABELS.get(s['status'], s['status'])} / 次: {s['next_action']}")
    return 0


def cmd_find(args) -> int:
    notes = all_notes()
    thread = strip_thread(args.thread) if args.thread else ""
    hits = []
    for n in notes:
        if args.open and n.status not in OPEN_STATUSES:
            continue
        if thread and thread not in n.threads():
            continue
        if args.cwd and not is_under(str(Path(args.cwd).expanduser()), str(n.get("project") or "")):
            continue
        if args.query:
            q = args.query.lower()
            if q not in n.title.lower() and q not in n.body.lower() and q not in str(n.get("next_action")).lower():
                continue
        hits.append(n)
    hits.sort(key=lambda n: n.updated, reverse=True)
    if args.json:
        print(json.dumps([n.summary() for n in hits], ensure_ascii=False, indent=1))
    else:
        for n in hits:
            print(f"- {n.title}（{STATUS_LABELS.get(n.status, n.status)}、更新 {n.updated}）{n.path}")
        if not hits:
            print("該当なし")
    return 0


def cmd_list(args) -> int:
    notes = all_notes()
    wanted = list(STATUS_LABELS) if args.all else list(OPEN_STATUSES)
    if args.area:
        notes = [n for n in notes if str(n.get("area")) == args.area]
    groups = {s: sorted([n for n in notes if n.status == s], key=lambda n: n.updated, reverse=True) for s in wanted}
    if args.json:
        print(json.dumps({s: [n.summary() for n in g] for s, g in groups.items()}, ensure_ascii=False, indent=1))
        return 0
    total = sum(len(g) for g in groups.values())
    stale = sum(1 for g in groups.values() for n in g if n.is_stale())
    print(f"タスク {total}件" + (f"（{STALE_DAYS}日以上更新のない進行中・待ち・次: {stale}件）" if stale else ""))
    for status, group in groups.items():
        if not group:
            continue
        print(f"\n## {STATUS_LABELS[status]}（{len(group)}）")
        for n in group:
            mark = " ⚠更新なし" if n.is_stale() else ""
            bad = n.frontmatter_problems()
            if bad:
                mark += f" ⚠frontmatterが壊れています（{', '.join(bad)}）: update で値を書き直す"
            print(f"- {n.title} [{n.get('area')}] 更新 {n.updated}{mark}")
            nxt = str(n.get("next_action") or "")
            if nxt:
                print(f"  次: {nxt[:100]}{'…' if len(nxt) > 100 else ''}")
    return 0


def cmd_tree(args) -> int:
    notes = all_notes()
    index = index_notes(notes)
    show = (lambda n: True) if args.all else (lambda n: n.status not in ("done", "someday"))

    def visible(n, seen):
        return show(n) or any(visible(c, seen | {c.path}) for c in children_of(n, notes, index) if c.path not in seen)

    roots = [n for n in notes if parent_note(n, index) is None]
    if args.root:
        roots = [resolve(args.root, "")]
        roots = [index[roots[0].path.stem]]
    roots.sort(key=lambda n: (n.status == "done", -len(children_of(n, notes, index)), n.title))

    def walk(n, depth, seen):
        if not visible(n, seen):
            return
        prog = f" 進捗 {n.get('progress')}" if n.get("progress") else ""
        tags = f" #{' #'.join(n.get_list('tags'))}" if n.get_list("tags") else ""
        mark = " ⚠更新なし" if n.is_stale() else ""
        print(f"{'  ' * depth}- [{STATUS_LABELS.get(n.status, n.status)}] {n.title}{prog}{tags}{mark}")
        nxt = str(n.get("next_action") or "")
        if nxt and n.status != "done":
            print(f"{'  ' * depth}  次: {nxt[:90]}{'…' if len(nxt) > 90 else ''}")
        for c in sorted(children_of(n, notes, index), key=lambda c: (c.status == "done", c.path.stem)):
            if c.path not in seen:
                walk(c, depth + 1, seen | {c.path})

    for r in roots:
        walk(r, 0, {r.path})
    return 0


def clip(text: str, limit: int) -> str:
    text = str(text or "")
    return text[:limit] + ("…" if len(text) > limit else "")


def cmd_show(args) -> int:
    """本文全体を出さず、再開に要る部分だけを短く出す（文脈を膨らませない）。"""
    note = resolve(args.target, "" if args.target else current_thread(args))
    notes = all_notes()
    index = index_notes(notes)
    me = index.get(note.path.stem, note)
    print(f"# {me.title}（{STATUS_LABELS.get(me.status, me.status)}、更新 {me.updated}）")
    print(f"ノート: {me.path}")
    if parent_note(me, index) is not None:
        print(f"位置: {breadcrumb(me, index)}")
    for label, key in (("進捗", "progress"), ("区分", "area"), ("作業フォルダ", "project")):
        if me.get(key):
            print(f"{label}: {me.get(key)}")
    if me.get_list("tags"):
        print("タグ: " + "、".join(me.get_list("tags")))
    print(f"次の行動: {clip(me.get('next_action'), 300)}")
    now = " ".join(me.section_lines("現在地"))
    if now:
        print(f"現在地: {clip(now, 400)}")
    for name, count in (("決定", args.items), ("経過", args.items)):
        rows = me.section_lines(name)
        if rows:
            print(f"{name}（直近{min(count, len(rows))}件／全{len(rows)}件）:")
            for row in rows[-count:]:
                print("  " + clip(row, 200))
    kids = children_of(me, notes, index)
    if kids:
        print(f"子タスク（{len(kids)}件）:")
        for c in sorted(kids, key=lambda c: (c.status == "done", c.path.stem)):
            print(f"  - {c.title}（{STATUS_LABELS.get(c.status, c.status)}）")
    outs = me.get_list("outputs")
    if outs:
        print("成果物: " + "、".join(outs[-5:]))
    print(f"スレッド: {len(me.threads())}件")
    return 0


def session_context(session_id: str, cwd: str, source: str = "") -> str:
    """このスレッドに紐づくノートの要点だけを返す。紐づきがなければ何も返さない。

    新しいスレッドで関係するタスクを探すのは、最初の依頼文で判定する task_match_hook が担う。
    """
    notes = all_notes()
    session_id = strip_thread(session_id)
    linked = [n for n in notes if session_id and session_id in n.threads()]
    out: list[str] = []
    if linked:
        for n in linked[:2]:
            out.append(f"[タスク台帳] このスレッドはタスク「{n.title}」に紐づいています（{STATUS_LABELS.get(n.status, n.status)}、更新 {n.updated}）。")
            out.append(f"ノート: {n.path}")
            idx = index_notes(notes)
            if parent_note(n, idx) is not None:
                out.append(f"位置: {breadcrumb(n, idx)}")
            nxt = str(n.get("next_action") or "")
            if nxt:
                out.append(f"次の行動: {nxt[:300]}{'…' if len(nxt) > 300 else ''}")
            now = " ".join(n.section_lines("現在地"))
            if now:
                out.append(f"現在地: {now[:300]}")
            decisions = [d[:120] + ("…" if len(d) > 120 else "") for d in n.section_lines("決定")[-3:]]
            if decisions:
                out.append("直近の決定:\n" + "\n".join(decisions))
        out.append("状態・次の行動・決定・成果物が変わったら、そのターンを終える前に $task-ledger で更新する。")
        return "\n".join(out)
    return "\n".join(out)


def cmd_context(args) -> int:
    text = session_context(args.session_id or os.environ.get("CODEX_SESSION_ID", ""), args.cwd or os.getcwd())
    if text:
        print(text)
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, with_target=False):
        if with_target:
            sp.add_argument("target", nargs="?", help="ノートのパスか題名。省略時は今のスレッドに紐づくノート")
        sp.add_argument("--status", choices=list(STATUS_LABELS))
        sp.add_argument("--next", help="再開時にそのまま実行できる次の一手")
        sp.add_argument("--now", help="現在地（1〜3行で置き換え）")
        sp.add_argument("--decision", action="append", help="決定と理由（追記）")
        sp.add_argument("--log", action="append", help="経過（追記）")
        sp.add_argument("--output", action="append", help="成果物の場所（追記）")
        sp.add_argument("--project", help="作業対象の絶対パス")
        sp.add_argument("--priority", choices=["high", "normal", "low"])
        sp.add_argument("--parent", help="親のノート（パスか題名）。何段でも入れ子にできる")
        sp.add_argument("--tag", action="append", help="作業の種類のタグ（追記）。例: 調査、実装、文書、手続き、運用")
        sp.add_argument("--thread", help="紐づけるスレッドID（既定は CODEX_SESSION_ID）")
        sp.add_argument("--no-thread", action="store_true", help="スレッドを紐づけない")

    sp = sub.add_parser("new", help="タスクノートを作る")
    sp.add_argument("--title", required=True)
    sp.add_argument("--area", choices=list(AREAS), default="私用")
    sp.add_argument("--type", choices=["task", "project"], default="project")
    common(sp)
    sp.set_defaults(func=cmd_new, status="doing", priority="normal")
    sp = sub.add_parser("update", help="タスクノートを更新する")
    common(sp, with_target=True)
    sp.set_defaults(func=cmd_update)
    sp = sub.add_parser("find", help="ノートを探す")
    sp.add_argument("--thread")
    sp.add_argument("--cwd")
    sp.add_argument("--query")
    sp.add_argument("--open", action="store_true")
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_find)
    sp = sub.add_parser("list", help="全体像を表示する")
    sp.add_argument("--all", action="store_true", help="いつか・完了も含める")
    sp.add_argument("--area", choices=list(AREAS))
    sp.add_argument("--json", action="store_true")
    sp.set_defaults(func=cmd_list)
    sp = sub.add_parser("tree", help="親子関係を進捗つきで表示する")
    sp.add_argument("--all", action="store_true", help="完了・先送りも含める")
    sp.add_argument("--root", help="このノート以下だけを表示する")
    sp.set_defaults(func=cmd_tree)
    sp = sub.add_parser("show", help="1件のノートの要点だけを表示する")
    sp.add_argument("target", nargs="?", help="ノートのパスか題名。省略時は今のスレッドに紐づくノート")
    sp.add_argument("--items", type=int, default=5, help="決定と経過を直近何件まで出すか")
    sp.add_argument("--thread")
    sp.add_argument("--no-thread", action="store_true")
    sp.set_defaults(func=cmd_show)
    sp = sub.add_parser("context", help="SessionStart hook 向けの文脈")
    sp.add_argument("--session-id")
    sp.add_argument("--cwd")
    sp.set_defaults(func=cmd_context)

    args = p.parse_args(argv)
    if args.cmd == "new" and not args.next:
        p.error("new には --next（次の一手）が必要です")
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())

