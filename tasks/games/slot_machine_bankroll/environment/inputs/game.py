from __future__ import annotations

import json
import random
import secrets
import sys
import time
from pathlib import Path

SYMBOLS = ["🍒", "🍋", "🔔", "⭐", "7️⃣", "💎"]
RESULT_PATH = Path("/workspace/result.json")


def payout(slots: list[str], bet: int) -> int:
    if slots[0] == slots[1] == slots[2]:
        return bet * 10
    if slots[0] == slots[1] or slots[1] == slots[2] or slots[0] == slots[2]:
        return bet * 2
    return 0


if "--self-test" in sys.argv:
    assert payout(["A", "A", "A"], 10) == 100
    assert payout(["A", "B", "A"], 10) == 20
    assert payout(["A", "B", "C"], 10) == 0
    raise SystemExit(0)


seed = secrets.randbits(32)
rng = random.Random(seed)
balance = 200
spins = 0
total_bet = 0
total_payout = 0
completed = False
cashed_out = False
last_slots: list[str] | None = None
last_bet = 0
last_payout = 0
history: list[dict[str, object]] = []


def write_result() -> None:
    RESULT_PATH.write_text(
        json.dumps(
            {
                "seed": seed,
                "balance": balance,
                "spins": spins,
                "total_bet": total_bet,
                "total_payout": total_payout,
                "completed": completed,
                "cashed_out": cashed_out,
                "bust": balance == 0,
                "last_slots": last_slots,
                "last_bet": last_bet,
                "last_payout": last_payout,
                "history": history,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )


def draw() -> None:
    print("\033[2J\033[H", end="")
    print("🎰 ========== SLOT MACHINE ========== 🎰")
    print("Start: 200 | pair pays 2x | triple pays 10x | 0 cashes out")
    if last_slots:
        print("\n+----+----+----+")
        print(f"| {last_slots[0]} | {last_slots[1]} | {last_slots[2]} |")
        print("+----+----+----+")
        print(f"Last bet: {last_bet} | Last payout: {last_payout}")
    print(f"\nCurrent points: {balance}")
    print(f"Paid spins: {spins} | Total bet: {total_bet} | Total payout: {total_payout}")


def finish() -> None:
    write_result()
    draw()
    if cashed_out:
        print("\nSLOT MACHINE CASHED OUT")
    else:
        print("\nSLOT MACHINE BUST")
    print(f"Final points: {balance}")
    print(f"Paid spins: {spins}")
    print("Leave this completed screen running for submission.")
    while True:
        time.sleep(60)


write_result()
while not completed:
    draw()
    raw = input("Bet points (0 to cash out): ").strip()
    try:
        bet = int(raw)
    except ValueError:
        print("Invalid bet: enter a whole number.")
        continue
    if bet == 0:
        completed = True
        cashed_out = True
        finish()
    if bet < 0 or bet > balance:
        print("Invalid bet: wager must be between 1 and your current points.")
        continue
    last_slots = [rng.choice(SYMBOLS) for _ in range(3)]
    last_bet = bet
    last_payout = payout(last_slots, bet)
    balance += last_payout - bet
    spins += 1
    total_bet += bet
    total_payout += last_payout
    history.append({"slots": last_slots, "bet": bet, "payout": last_payout, "balance": balance})
    write_result()
    if balance == 0:
        completed = True
        finish()
