# -*- coding: utf-8 -*-
"""SQLite 记忆存储层，用于阿尔卑斯桌宠的记忆系统。"""

import os
import sqlite3
import json
import threading
import uuid
from datetime import datetime

import numpy as np


class MemoryDB:
    """基于 SQLite 的记忆存储，当前以整表替换方式与内存 dict 同步。"""

    def __init__(self, db_path):
        self.db_path = db_path
        self._conn = None
        self._lock = threading.Lock()

    def connect(self):
        if self._conn is None:
            os.makedirs(os.path.dirname(self.db_path), exist_ok=True)
            self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._init_table()
        return self._conn

    def close(self):
        if self._conn is not None:
            self._conn.close()
            self._conn = None

    def _init_table(self):
        conn = self.connect()
        conn.execute("""
            CREATE TABLE IF NOT EXISTS memories (
                id TEXT PRIMARY KEY,
                type TEXT,
                content TEXT,
                embedding BLOB,
                importance REAL,
                access_count INTEGER,
                last_accessed_at TEXT,
                evidence_count INTEGER,
                archived INTEGER,
                archived_at TEXT,
                starred INTEGER,
                starred_at TEXT,
                source TEXT,
                created_at TEXT,
                observation TEXT,
                description TEXT,
                evidence TEXT,
                kind TEXT,
                used_count INTEGER,
                last_used_at TEXT,
                user_hits INTEGER,
                last_user_hit_at TEXT,
                last_injected_at TEXT,
                level TEXT,
                weight REAL,
                links TEXT,
                evidence_dates TEXT,
                invalid_at TEXT,
                superseded_by TEXT,
                tension INTEGER,
                tension_dates TEXT
            )
        """)
        # 兼容旧库：缺列时补列（性格画像的观察内容/描述/证据列表）
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(memories)").fetchall()]
        if "observation" not in cols:
            conn.execute("ALTER TABLE memories ADD COLUMN observation TEXT")
        if "description" not in cols:
            conn.execute("ALTER TABLE memories ADD COLUMN description TEXT")
        if "evidence" not in cols:
            conn.execute("ALTER TABLE memories ADD COLUMN evidence TEXT")
        if "archived_at" not in cols:
            conn.execute("ALTER TABLE memories ADD COLUMN archived_at TEXT")
        if "starred" not in cols:
            conn.execute("ALTER TABLE memories ADD COLUMN starred INTEGER")
        if "starred_at" not in cols:
            conn.execute("ALTER TABLE memories ADD COLUMN starred_at TEXT")
        # 10/28：kind / 三个计数器（老库补列）
        for _col, _ddl in (
            ("kind", "ALTER TABLE memories ADD COLUMN kind TEXT"),
            ("used_count", "ALTER TABLE memories ADD COLUMN used_count INTEGER"),
            ("last_used_at", "ALTER TABLE memories ADD COLUMN last_used_at TEXT"),
            ("user_hits", "ALTER TABLE memories ADD COLUMN user_hits INTEGER"),
            ("last_user_hit_at", "ALTER TABLE memories ADD COLUMN last_user_hit_at TEXT"),
            ("last_injected_at", "ALTER TABLE memories ADD COLUMN last_injected_at TEXT"),
            # 11/14：印象卡（v2）—— level 分层 / weight 加法强化 / links 指回事件 / 改口痕迹
            ("level", "ALTER TABLE memories ADD COLUMN level TEXT"),
            ("weight", "ALTER TABLE memories ADD COLUMN weight REAL"),
            ("links", "ALTER TABLE memories ADD COLUMN links TEXT"),
            ("evidence_dates", "ALTER TABLE memories ADD COLUMN evidence_dates TEXT"),
            ("invalid_at", "ALTER TABLE memories ADD COLUMN invalid_at TEXT"),
            ("superseded_by", "ALTER TABLE memories ADD COLUMN superseded_by TEXT"),
            ("tension", "ALTER TABLE memories ADD COLUMN tension INTEGER"),
            ("tension_dates", "ALTER TABLE memories ADD COLUMN tension_dates TEXT"),
            ("boxes", "ALTER TABLE memories ADD COLUMN boxes TEXT"),
            ("updated_at", "ALTER TABLE memories ADD COLUMN updated_at TEXT"),
        ):
            if _col not in cols:
                conn.execute(_ddl)
        conn.commit()

    def replace_all(self, data):
        """清空并写入整份记忆数据（按 id 保留既有向量）"""
        with self._lock:
            conn = self.connect()
            # 先取出旧向量（id -> BLOB），整表重写时按 id 还原，避免向量丢失
            old_vec = {}
            try:
                for r in conn.execute("SELECT id, embedding FROM memories").fetchall():
                    if r["embedding"]:
                        old_vec[r["id"]] = r["embedding"]
            except Exception:
                old_vec = {}
            conn.execute("DELETE FROM memories")
            now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")

            for item in data.get("topics", []):
                self._insert_item(conn, "topic", item, now, old_vec.get(item.get("id")))
            for item in data.get("events", []):
                self._insert_item(conn, "event", item, now, old_vec.get(item.get("id")))
            for item in data.get("profile", {}).get("traits", []):
                self._insert_trait(conn, item, now, old_vec.get(item.get("id")))
            # 关系形象：以 __relation__ 特殊行持久化（content=标记, observation=总结）
            rel = data.get("profile", {}).get("relation")
            if isinstance(rel, dict) and (rel.get("content") or "").strip():
                conn.execute(
                    "INSERT OR REPLACE INTO memories "
                    "(id, type, content, embedding, importance, access_count,"
                    " last_accessed_at, evidence_count, archived, source, created_at, observation)"
                    " VALUES (?, ?, ?, NULL, ?, 0, ?, ?, 0, '', ?, ?)",
                    ("__relation__", "profile", "__relation__",
                     0.5,  # 关系形象已取消「确信度」，importance 列仅占位
                     rel.get("updated_at", now),
                     int(rel.get("evidence_count", 1)),
                     rel.get("updated_at", now),
                     (rel.get("content") or "").strip()),
                )

            # 10/28：自我认知层（self/about_user/lesson）—— 每行一个 note
            for note in (data.get("profile", {}).get("notes") or []):
                self._insert_note(conn, note, now, old_vec.get(note.get("id")))
            # 10/28：about_user 单独一条列表（界面上归性格画像）
            for note in (data.get("profile", {}).get("user_notes") or []):
                self._insert_note(conn, note, now, old_vec.get(note.get("id")))

            # 11/14：印象卡（v2 的 L2 层）
            for imp in (data.get("impressions") or []):
                self._insert_impression(conn, imp, now, old_vec.get(imp.get("id")))

            conn.commit()

    def set_embedding(self, item_id, vec):
        """为某条记忆写入/更新向量（vec: np.ndarray）"""
        if item_id is None:
            return
        with self._lock:
            conn = self.connect()
            conn.execute("UPDATE memories SET embedding=? WHERE id=?",
                         (np.asarray(vec, dtype=np.float32).tobytes(), item_id))
            conn.commit()

    def load_embeddings(self):
        """读取全部记忆向量：{id: np.ndarray(float32)}"""
        with self._lock:
            conn = self.connect()
            out = {}
            for r in conn.execute("SELECT id, embedding FROM memories").fetchall():
                b = r["embedding"]
                if b:
                    try:
                        out[r["id"]] = np.frombuffer(b, dtype=np.float32).copy()
                    except Exception:
                        pass
            return out

    def _insert_item(self, conn, type_name, item, now, embedding_blob=None):
        conn.execute(
            """
            INSERT OR REPLACE INTO memories
            (id, type, content, embedding, importance,
             evidence_count, archived, archived_at, starred, starred_at,
             source, created_at, kind, used_count, last_used_at,
             last_injected_at, boxes, updated_at, superseded_by)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.get("id") or str(uuid.uuid4())[:8],
                type_name,
                item.get("content", ""),
                embedding_blob,
                float(item.get("importance", 0.5)),
                int(item.get("evidence_count", 1)),
                1 if item.get("archived", False) else 0,
                item.get("archived_at"),      # 归档时刻：满 ARCHIVE_TTL_DAYS 天彻底删除
                1 if item.get("starred", False) else 0,   # 收藏：置顶、不参与归档
                item.get("starred_at"),       # 收藏时刻：收藏块内按它倒序（最近收藏在最上面）
                item.get("source", ""),
                item.get("created_at", now),
                item.get("kind") or "experience",
                int(item.get("used_count", 0)),
                item.get("last_used_at"),
                item.get("last_injected_at"),
                json.dumps(item.get("boxes") or [], ensure_ascii=False),
                item.get("updated_at") or item.get("created_at") or now,
                item.get("superseded_by"),
            )
        )

    def _insert_note(self, conn, item, now, embedding_blob=None):
        """自我认知层的一行（self / about_user / lesson）"""
        conn.execute(
            """
            INSERT OR REPLACE INTO memories
            (id, type, content, embedding, importance, access_count, last_accessed_at,
             evidence_count, archived, archived_at, starred, starred_at, source, created_at, kind)
            VALUES (?, 'note', ?, ?, ?, 0, ?, ?, 0, NULL, ?, ?, '', ?, ?)
            """,
            (
                item.get("id") or str(uuid.uuid4())[:8],
                item.get("content", ""),
                embedding_blob,
                0.9,
                item.get("updated_at", now),
                int(item.get("evidence_count", 1)),
                1 if item.get("starred", False) else 0,
                item.get("starred_at"),
                item.get("created_at", now),
                item.get("kind") or "self",
            )
        )

    def _insert_impression(self, conn, item, now, embedding_blob=None):
        """印象卡：一句话看法 + 它指向的事件 + 分层/权重/改口痕迹（v2，11/14）"""
        conn.execute(
            """
            INSERT OR REPLACE INTO memories
            (id, type, content, embedding, importance, access_count, last_accessed_at,
             evidence_count, archived, archived_at, starred, starred_at, source, created_at,
             kind, used_count, last_used_at, user_hits, last_user_hit_at, last_injected_at,
             level, weight, links, evidence_dates, invalid_at, superseded_by,
             tension, tension_dates)
            VALUES (?, 'impression', ?, ?, ?, 0, ?, ?, 0, NULL, 0, NULL, '', ?, 'impression',
                    0, NULL, 0, NULL, NULL, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.get("id") or str(uuid.uuid4())[:8],
                item.get("text", ""),
                embedding_blob,
                float(item.get("importance", 0.6)),
                item.get("updated_at", now),
                int(item.get("evidence_count", 1)),
                item.get("created_at", now),
                item.get("level") or "normal",
                float(item.get("weight", 1.0)),
                json.dumps(item.get("links") or [], ensure_ascii=False),
                json.dumps(item.get("evidence_dates") or [], ensure_ascii=False),
                item.get("invalid_at"),
                item.get("superseded_by"),
                int(item.get("tension") or 0),
                json.dumps(item.get("tension_dates") or [], ensure_ascii=False),
            )
        )

    def _insert_trait(self, conn, item, now, embedding_blob=None):
        conn.execute(
            """
            INSERT OR REPLACE INTO memories
            (id, type, content, embedding, importance, access_count,
             last_accessed_at, evidence_count, archived, source, created_at,
             observation, description, evidence)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                item.get("id") or str(uuid.uuid4())[:8],
                "profile",
                item.get("trait", ""),
                embedding_blob,
                float(item.get("confidence", 0.5)),
                int(item.get("evidence_count", 1)),
                item.get("updated_at", now),
                int(item.get("evidence_count", 1)),
                0,
                "",
                item.get("created_at", now),
                item.get("observation", ""),
                item.get("description", ""),
                json.dumps(item.get("evidence") or [], ensure_ascii=False),
            )
        )

    def load_all(self):
        """从数据库读出完整记忆 dict。"""
        with self._lock:
            conn = self.connect()
            rows = conn.execute("SELECT * FROM memories").fetchall()
            topics = []
            events = []
            traits = []
            notes = []
            user_notes = []
            impressions = []
            relation = None

            for row in rows:
                rtype = row["type"]
                if rtype == "topic":
                    topics.append(self._row_to_topic(row))
                elif rtype == "event":
                    events.append(self._row_to_event(row))
                elif rtype == "note":
                    # 10/28：按 kind 分流 —— self/lesson 是自我认知，about_user 是"关于他"
                    _n = self._row_to_note(row)
                    if _n.get("kind") == "about_user":
                        user_notes.append(_n)
                    else:
                        notes.append(_n)
                elif rtype == "impression":
                    impressions.append(self._row_to_impression(row))
                elif rtype == "profile":
                    if row["content"] == "__relation__":
                        relation = {
                            "content": row["observation"] or "",
                            "evidence_count": row["evidence_count"],
                            "updated_at": row["last_accessed_at"],
                        }
                    else:
                        traits.append(self._row_to_trait(row))

            return {
                "topics": topics,
                "events": events,
                "impressions": impressions,
                "profile": {"traits": traits, "relation": relation,
                            "notes": notes, "user_notes": user_notes},
            }

    def _row_to_topic(self, row):
        return {
            "id": row["id"],
            "content": row["content"],
            "created_at": row["created_at"],
            "importance": row["importance"],
            "evidence_count": row["evidence_count"],
            "archived": bool(row["archived"]),
            "archived_at": row["archived_at"],
            "starred": bool(row["starred"]),
            "starred_at": row["starred_at"],
            "kind": row["kind"] if "kind" in row.keys() else "experience",
            "used_count": (row["used_count"] if "used_count" in row.keys() else 0) or 0,
            "last_used_at": row["last_used_at"] if "last_used_at" in row.keys() else None,
            "last_injected_at": row["last_injected_at"] if "last_injected_at" in row.keys() else None,
            "boxes": self._row_json_list(row, "boxes"),
            "updated_at": (row["updated_at"] if "updated_at" in row.keys() else None) or row["created_at"],
            "superseded_by": row["superseded_by"] if "superseded_by" in row.keys() else None,
        }

    def _row_to_event(self, row):
        return {
            "id": row["id"],
            "content": row["content"],
            "created_at": row["created_at"],
            "importance": row["importance"],
            "evidence_count": row["evidence_count"],
            "archived": bool(row["archived"]),
            "archived_at": row["archived_at"],
            "starred": bool(row["starred"]),
            "starred_at": row["starred_at"],
            "source": row["source"],
            "kind": row["kind"] if "kind" in row.keys() else "experience",
            "used_count": (row["used_count"] if "used_count" in row.keys() else 0) or 0,
            "last_used_at": row["last_used_at"] if "last_used_at" in row.keys() else None,
            "last_injected_at": row["last_injected_at"] if "last_injected_at" in row.keys() else None,
            "boxes": self._row_json_list(row, "boxes"),
            "updated_at": (row["updated_at"] if "updated_at" in row.keys() else None) or row["created_at"],
            "superseded_by": row["superseded_by"] if "superseded_by" in row.keys() else None,
        }

    @staticmethod
    def _row_json_list(row, name):
        try:
            raw = row[name] if name in row.keys() else None
            parsed = json.loads(raw) if raw else []
            return [str(x) for x in parsed if x] if isinstance(parsed, list) else []
        except Exception:
            return []

    def _row_to_impression(self, row):
        def _arr(name):
            try:
                raw = row[name] if name in row.keys() else None
                parsed = json.loads(raw) if raw else []
                return [str(x) for x in parsed] if isinstance(parsed, list) else []
            except Exception:
                return []
        return {
            "id": row["id"],
            "who": row["source"] if ("source" in row.keys() and row["source"] in ("him", "her", "us")) else "him",
            "text": row["content"] or "",
            "level": (row["level"] if "level" in row.keys() else None) or "normal",
            "weight": float(row["weight"]) if ("weight" in row.keys() and row["weight"] is not None) else 1.0,
            "links": _arr("links"),
            "evidence_dates": _arr("evidence_dates"),
            "importance": row["importance"],
            "evidence_count": row["evidence_count"],
            "used_count": (row["used_count"] if "used_count" in row.keys() else 0) or 0,
            "last_used_at": row["last_used_at"] if "last_used_at" in row.keys() else None,
            "created_at": row["created_at"],
            "updated_at": row["last_accessed_at"],
            "invalid_at": row["invalid_at"] if "invalid_at" in row.keys() else None,
            "superseded_by": row["superseded_by"] if "superseded_by" in row.keys() else None,
            "tension": int(row["tension"]) if ("tension" in row.keys() and row["tension"] is not None) else 0,
            "tension_dates": _arr("tension_dates"),
        }

    def _row_to_note(self, row):
        return {
            "id": row["id"],
            "content": row["content"],
            "kind": row["kind"] if "kind" in row.keys() else "self",
            "created_at": row["created_at"],
            "updated_at": row["last_accessed_at"],
            "evidence_count": row["evidence_count"],
            "starred": bool(row["starred"]) if "starred" in row.keys() else False,
            "starred_at": row["starred_at"] if "starred_at" in row.keys() else None,
        }

    def _row_to_trait(self, row):
        evidence = []
        try:
            raw = row["evidence"]
            if raw:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    evidence = [str(e) for e in parsed if str(e).strip()]
        except Exception:
            evidence = []
        # 兼容旧库：只有 observation 没有 description 的行，观察文本当作描述兜底
        desc = row["description"] or ""
        if not desc:
            desc = row["observation"] or ""
        return {
            "id": row["id"],
            "trait": row["content"],
            "description": desc,
            "evidence": evidence,
            "created_at": row["created_at"],
            "updated_at": row["last_accessed_at"],
        }

    def has_data(self):
        with self._lock:
            conn = self.connect()
            row = conn.execute("SELECT COUNT(*) AS c FROM memories").fetchone()
            return row["c"] > 0
