"""Tests for --team-summary, Antigravity 429 + SQLite protobuf usage, and Gemini CLI token counting."""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timezone

ROOT = os.path.join(os.path.dirname(__file__), "..")
SCRIPT = os.path.join(ROOT, "lid_check.py")


def _varint(n):
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _fld_int(num, val):
    return _varint((num << 3) | 0) + _varint(val)


def _fld_bytes(num, blob):
    return _varint((num << 3) | 2) + _varint(len(blob)) + blob


def _ag_step_meta(ts_epoch):
    ts_msg = _fld_int(1, int(ts_epoch)) + _fld_int(2, 0)
    return _fld_bytes(1, ts_msg)


def _ag_gen_blob(inp, out, cw, cr, step_idx):
    usage = _fld_int(2, inp) + _fld_int(3, out) + _fld_int(4, cw) + _fld_int(5, cr)
    pair = _fld_bytes(1, b"last_step_index") + _fld_bytes(2, str(step_idx).encode("ascii"))
    meta = _fld_bytes(4, usage) + _fld_bytes(20, pair)
    return _fld_bytes(1, meta)


def _run(*args):
    env = dict(os.environ, TZ="UTC")
    return subprocess.run([sys.executable, SCRIPT, *args], capture_output=True, text=True, env=env)


class TeamSummaryTests(unittest.TestCase):
    def test_empty_home_exits_cleanly(self):
        with tempfile.TemporaryDirectory() as home:
            r = _run("--team-summary", "--home", home, "--no-pmset", "--json", "--now", "2026-12-03T12:00:00Z")
            self.assertEqual(r.returncode, 0, r.stderr)
            data = json.loads(r.stdout)
            self.assertEqual(data["privacy"], {"no_prompts": True, "no_paths": True, "no_network": True})
            self.assertEqual(data["tools"]["antigravity"]["quota_429_hits"], 0)
            self.assertEqual(data["tools"]["gemini_cli"]["requests"], 0)

    def test_antigravity_gemini_claude_codex_and_no_leakage(self):
        now_dt = datetime(2026, 12, 3, 12, 0, 0, tzinfo=timezone.utc)
        old_dt = datetime(2026, 11, 1, 12, 0, 0, tzinfo=timezone.utc)
        recent_dt = datetime(2026, 12, 3, 10, 0, 0, tzinfo=timezone.utc)

        with tempfile.TemporaryDirectory() as home:
            # 1. Antigravity 429 log (1 expired on Dec 1, 1 active at 11:30Z resetting in 1h30m)
            ag_log_dir = os.path.join(home, ".gemini", "antigravity-cli", "log")
            os.makedirs(ag_log_dir, exist_ok=True)
            log_path = os.path.join(ag_log_dir, "cli-20261203_100000.log")
            with open(log_path, "w") as fh:
                fh.write("W1201 09:00:00.123456 123 agy.go:1] ResourceExhausted: Quota exceeded. Resets in 30m\n")
                fh.write("E1203 11:30:00.123456 123 agy.go:1] Individual quota reached: Model quota limit exceeded. Resets in 1h30m\n")

            # 2. Antigravity SQLite DB (step 5 in-window, step 1 out-of-window)
            ag_conv_dir = os.path.join(home, ".gemini", "antigravity", "conversations")
            os.makedirs(ag_conv_dir, exist_ok=True)
            db_path = os.path.join(ag_conv_dir, "conv1.db")
            conn = sqlite3.connect(db_path)
            conn.execute("CREATE TABLE steps (idx INTEGER PRIMARY KEY, step_type INTEGER, status INTEGER, metadata BLOB)")
            conn.execute("CREATE TABLE gen_metadata (idx INTEGER PRIMARY KEY, data BLOB)")
            conn.execute("INSERT INTO steps VALUES (1, 14, 3, ?)", (_ag_step_meta(old_dt.timestamp()),))
            conn.execute("INSERT INTO steps VALUES (5, 14, 3, ?)", (_ag_step_meta(recent_dt.timestamp()),))
            conn.execute("INSERT INTO gen_metadata VALUES (1, ?)", (_ag_gen_blob(999, 999, 0, 0, 1),))
            conn.execute("INSERT INTO gen_metadata VALUES (2, ?)", (_ag_gen_blob(1200, 350, 200, 4000, 5),))
            conn.commit()
            conn.close()

            # 3. Gemini CLI JSONL with dedup & secret path/prompt check
            gem_dir = os.path.join(home, ".gemini", "tmp", "secret-payroll-repo", "chats")
            os.makedirs(gem_dir, exist_ok=True)
            gem_file = os.path.join(gem_dir, "session.jsonl")
            with open(gem_file, "w") as fh:
                fh.write(json.dumps({"type": "user", "content": "SECRET_PROMPT_LEAK_CHECK"}) + "\n")
                fh.write(json.dumps({
                    "type": "gemini", "id": "g1", "timestamp": "2026-12-03T10:05:00Z",
                    "tokens": {"input": 1000, "cached": 300, "output": 200, "thoughts": 50}
                }) + "\n")
                fh.write(json.dumps({
                    "$set": {"messages": [
                        {"type": "gemini", "id": "g1", "timestamp": "2026-12-03T10:05:00Z",
                         "tokens": {"input": 1000, "cached": 300, "output": 200, "thoughts": 50}},
                        {"type": "gemini", "id": "g2", "timestamp": "2026-12-03T10:15:00Z",
                         "tokens": {"input": 500, "cached": 100, "output": 80, "thoughts": 0}}
                    ]}
                }) + "\n")

            # 4. Claude Code minimal transcript under secret-payroll-repo
            cc_dir = os.path.join(home, ".claude", "projects", "-Users-dev-secret-payroll-repo")
            os.makedirs(cc_dir, exist_ok=True)
            with open(os.path.join(cc_dir, "sess1.jsonl"), "w") as fh:
                fh.write(json.dumps({
                    "type": "assistant", "requestId": "req1", "timestamp": "2026-12-03T11:00:00Z",
                    "message": {
                        "model": "claude-sonnet-4-5",
                        "content": [{"type": "text", "text": "SECRET_PROMPT_LEAK_CHECK"}],
                        "usage": {"input_tokens": 500, "output_tokens": 120,
                                  "cache_creation_input_tokens": 300, "cache_read_input_tokens": 2000}
                    }
                }) + "\n")

            # 5. Codex minimal rollout under ~/.codex/sessions/
            cx_dir = os.path.join(home, ".codex", "sessions", "2026", "12", "03")
            os.makedirs(cx_dir, exist_ok=True)
            with open(os.path.join(cx_dir, "rollout-test.jsonl"), "w") as fh:
                fh.write(json.dumps({
                    "type": "session_meta",
                    "payload": {"id": "019a0000-0000-7000-8000-000000000001"}
                }) + "\n")
                fh.write(json.dumps({
                    "type": "event_msg", "timestamp": "2026-12-03T11:10:00Z",
                    "payload": {"type": "user_message", "message": "SECRET_PROMPT_LEAK_CHECK"}
                }) + "\n")
                fh.write(json.dumps({
                    "type": "event_msg", "timestamp": "2026-12-03T11:11:00Z",
                    "payload": {
                        "type": "token_count",
                        "info": {
                            "total_token_usage": {"total_tokens": 1500},
                            "last_token_usage": {"input_tokens": 1200, "output_tokens": 300}
                        },
                        "rate_limits": {"primary": {"used_percent": 100, "resets_at": 1796306400}}
                    }
                }) + "\n")

            # Test --json output + privacy guarantees
            r_json = _run("--team-summary", "--home", home, "--no-pmset", "--days", "7",
                          "--now", now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "--json", "-q")
            self.assertEqual(r_json.returncode, 0, r_json.stderr)
            for secret in ("SECRET_PROMPT_LEAK_CHECK", "secret-payroll-repo", os.path.basename(home)):
                self.assertNotIn(secret, r_json.stdout)

            out = json.loads(r_json.stdout)
            t = out["tools"]
            self.assertEqual(t["claude_code"]["requests"], 1)
            self.assertEqual(t["claude_code"]["fresh_tokens"], 920)
            self.assertEqual(t["claude_code"]["cache_read_tokens"], 2000)

            self.assertEqual(t["codex"]["requests"], 1)
            self.assertEqual(t["codex"]["fresh_tokens"], 1500)
            self.assertEqual(t["codex"]["limit_hits"], 1)

            self.assertEqual(t["antigravity"]["generations"], 1)
            self.assertEqual(t["antigravity"]["fresh_tokens"], 1750)
            self.assertEqual(t["antigravity"]["cache_read_tokens"], 4000)
            self.assertEqual(t["antigravity"]["quota_429_hits"], 2)
            self.assertEqual(t["antigravity"]["active_cooldown_seconds"], 3600)

            self.assertEqual(t["gemini_cli"]["requests"], 2)
            self.assertEqual(t["gemini_cli"]["fresh_tokens"], 1430)
            self.assertEqual(t["gemini_cli"]["cache_read_tokens"], 400)

            # Test plain text output + privacy guarantees
            r_txt = _run("--team-summary", "--home", home, "--no-pmset", "--days", "7",
                         "--now", now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), "-q")
            self.assertEqual(r_txt.returncode, 0, r_txt.stderr)
            self.assertIn("codex:       requests=1, fresh_tokens=1,500, limit_hits=1", r_txt.stdout)
            self.assertIn("antigravity: generations=1, fresh_tokens=1,750, quota_429_hits=2, active_cooldown_sec=3600", r_txt.stdout)
            self.assertIn("gemini_cli:  requests=2, fresh_tokens=1,430, cache_read=400", r_txt.stdout)
            self.assertIn("privacy: no_prompts, no_paths, no_network", r_txt.stdout)
            for secret in ("SECRET_PROMPT_LEAK_CHECK", "secret-payroll-repo", os.path.basename(home)):
                self.assertNotIn(secret, r_txt.stdout)


if __name__ == "__main__":
    unittest.main()
