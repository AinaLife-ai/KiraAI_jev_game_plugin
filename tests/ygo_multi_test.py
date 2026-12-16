"""Auto-mode multi-card decisions (tributes / select-sum) test.

Run: python3 tests/ygo_multi_test.py
"""
from __future__ import annotations
import _bootstrap  # noqa: E402,F401

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import kira_stubs  # noqa: E402
kira_stubs.install()

from jev_game_plugin.engine import DecisionEngine  # noqa: E402
from jev_game_plugin.jev.gate import DecisionGate  # noqa: E402
from jev_game_plugin.jev.ygo_state import build_ygo_questions  # noqa: E402

PASS = 0
FAIL = 0


def check(name, cond, detail=""):
    global PASS, FAIL
    if cond:
        PASS += 1
        print(f"  ✓ {name}")
    else:
        FAIL += 1
        print(f"  ✗ {name} {detail}")


def sample_snapshot():
    return {
        "stage": "dueling",
        "game": {
            "is_duel_active": True, "has_duel": True, "turn": 2, "phase": "main1",
            "is_my_turn": True, "my_lp": 8000, "op_lp": 8000,
            "hand": [], "field_my": [], "field_op": [],
            "multi_select": {"min": 1, "max": 2, "sum": 3, "sum_mode": True, "cancelable": False},
            "decision": {"kind": "sum", "hint": "选择卡片（数值合计需 = 3）"},
            "legal_actions": [
                {"action": "select_card", "card": "A", "sum_value": 1, "sum_value2": 1},
                {"action": "select_card", "card": "B", "sum_value": 2, "sum_value2": 2},
                {"action": "select_card", "card": "C", "sum_value": 3, "sum_value2": 3},
            ],
        },
    }


def test_combo_questions():
    print("== multi-select combo questions ==")
    snap = sample_snapshot()
    qs = build_ygo_questions(snap, goal="win")
    check("next_action present", "next_action" in qs)
    crit = set(qs["next_action"]["criteria"])
    # Valid exact-sum combos of size 1..2: {C} and {A,B}
    check("valid exact-sum combos only", crit == {"2", "0,1"}, str(crit))
    check("criteria descriptions keep cards", any("A" in v and "B" in v for v in qs["next_action"]["criteria"].values()))


class FakeAdapter:
    name = "ygo_engine"

    def __init__(self):
        self.submitted = []
        self.acted = []
        self._state = sample_snapshot()

    def start(self):
        return True

    def stop(self):
        pass

    def health(self):
        return True

    def get_state(self):
        return self._state

    def submit(self, payload):
        self.submitted.append(payload)
        self._state = {
            "stage": "dueling",
            "game": {
                "is_duel_active": True, "has_duel": True, "turn": 2, "phase": "main1",
                "is_my_turn": True, "my_lp": 8000, "op_lp": 8000,
                "legal_actions": [{"action": "switch", "phase": "end"}],
            },
        }
        return {"ok": True, "state": self._state}

    def act(self, steps):
        self.acted.extend(steps)
        return True


class PickComboBackend:
    def __init__(self, choice="0,1"):
        self.choice = choice
        self.stats = {"sent": 0, "failed": 0, "input_tokens": 0, "last_ms": 0, "last_error": None}
        self._pending = None
        self.questions = []

    def ask_async(self, state, questions):
        self.stats["sent"] += 1
        self.questions.append(questions)
        self._pending = {"answers": {"next_action": {
            "type": "choice", "choice": self.choice,
            "confidence": 0.9, "probabilities": {self.choice: 0.9},
        }}}

    def ask_latest(self):
        p, self._pending = self._pending, None
        return p

    def ask_sync(self, state, questions):
        return {"answers": {}}


async def test_engine_submits_combo():
    print("== engine submits combo ==")
    adapter = FakeAdapter()
    backend = PickComboBackend("0,1")
    eng = DecisionEngine(adapter, backend, DecisionGate(), decision_hz=20,
                         game="ygo_engine", sid="t", auto_decision=True)
    await eng.start()
    await asyncio.sleep(0.08)
    await eng.stop()
    check("submitted combo option list", any(p.get("option") == "0,1" for p in adapter.submitted), str(adapter.submitted))
    check("engine recorded multi decision", any(d.get("mode") == "multi" for d in eng.recent_decisions),
          str(eng.recent_decisions[-2:]))


if __name__ == "__main__":
    test_combo_questions()
    asyncio.run(test_engine_submits_combo())
    print(f"\n== {PASS} passed, {FAIL} failed ==")
    sys.exit(1 if FAIL else 0)
