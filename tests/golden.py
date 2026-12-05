"""A synthetic, realistic ledger for the golden test: several years, importers with different writing styles,
transfers, card payments, trades, balances, prices, notes, a pushtag block, and a plugin.

Everything is generated from a fixed seed, so the ledger is the same on every run, and every balance assertion is true.
"""

from __future__ import annotations

import random
from collections import defaultdict
from datetime import date
from decimal import Decimal

YEARS = range(2021, 2025)
CENT = Decimal("0.01")

MAIN = """\
option "title" "Golden"
option "operating_currency" "USD"
option "booking_method" "FIFO"
plugin "beancount.plugins.implicit_prices"
include "accounts.beancount"
include "db.bdb"
"""

ACCOUNTS = """\
2020-01-01 open Assets:Bank:Checking USD
2020-01-01 open Assets:Bank:Savings USD
2020-01-01 open Assets:Broker:Cash USD
2020-01-01 open Assets:Broker:VTI VTI
2020-01-01 open Liabilities:CC:Visa USD
2020-01-01 open Income:Salary USD
2020-01-01 open Income:Interest USD
2020-01-01 open Income:Dividends USD
2020-01-01 open Income:Gains USD
2020-01-01 open Expenses:Food:Groceries USD
2020-01-01 open Expenses:Food:Restaurants USD
2020-01-01 open Expenses:Transport USD
2020-01-01 open Expenses:Home:Rent USD
2020-01-01 open Expenses:Home:Utilities USD
2020-01-01 open Expenses:Fees USD
2020-01-01 open Expenses:Travel USD
2020-01-01 open Equity:Opening-Balances USD
2020-01-01 commodity VTI
"""

MERCHANTS = {
    "Expenses:Food:Groceries": ["Grocer", "Farm Stand", "Corner Store"],
    "Expenses:Food:Restaurants": ["Noodle Bar", "Pizzeria", "Cafe"],
    "Expenses:Transport": ["Transit Authority", "Gas Station"],
    "Expenses:Home:Utilities": ["Power Co", "Water Dept"],
}


def _money(rng, low, high) -> Decimal:
    return (Decimal(rng.randint(low * 100, high * 100)) / 100).quantize(CENT)


def _plain(n: Decimal) -> str:
    """A number the way a sloppy importer writes it: trailing zeros dropped."""
    return format(n.normalize(), "f")


def generate(seed: int = 7) -> dict[str, str]:
    """The ledger's files, by path relative to its root."""
    rng = random.Random(seed)
    balances: dict[str, Decimal] = defaultdict(Decimal)
    card, bank, broker, payroll, misc = [], [], [], [], []

    def post(account, amount):
        balances[account] += amount

    bank.append('2020-12-31 * "Opening balance"\n  Assets:Bank:Checking   5000.00 USD\n  Equity:Opening-Balances\n')
    post("Assets:Bank:Checking", Decimal("5000.00"))
    lots: list[tuple[int, Decimal]] = []  # (units, cost) in FIFO order
    price = Decimal("200.00")

    for year in YEARS:
        for month in range(1, 13):
            # Card charges: `txn`, tags on the header line, category first, numbers without trailing zeros.
            for _ in range(rng.randint(4, 8)):
                category = rng.choice(list(MERCHANTS))
                payee = rng.choice(MERCHANTS[category])
                amount = _money(rng, 3, 120)
                day = rng.randint(1, 28)
                tags = " #weekend" if rng.random() < 0.2 else ""
                card.append(
                    f'{year}-{month:02d}-{day:02d} txn "{payee}" "Card purchase"{tags}\n'
                    f"  {category}   {_plain(amount)} USD\n"
                    "  Liabilities:CC:Visa\n"
                )
                post("Liabilities:CC:Visa", -amount)
            # Paying the card from checking, written with both amounts.
            owed = -balances["Liabilities:CC:Visa"]
            if owed:
                bank.append(
                    f'{year}-{month:02d}-25 * "Visa" "Card payment"\n'
                    f'  dtasof: "{year}-{month:02d}-26T06:00:00"\n'
                    f"  Liabilities:CC:Visa      {owed} USD\n"
                    f"  Assets:Bank:Checking    -{owed} USD\n"
                )
                post("Liabilities:CC:Visa", owed)
                post("Assets:Bank:Checking", -owed)
            # Salary, with withholding written as fees, split across categories.
            gross = Decimal("4200.00")
            fee = _money(rng, 5, 15)
            payroll.append(
                f'{year}-{month:02d}-15 * "Employer" "Salary"\n'
                f"  Income:Salary          -{gross} USD\n"
                f"  Expenses:Fees              {fee} USD\n"
                f"  Assets:Bank:Checking\n"
            )
            post("Assets:Bank:Checking", gross - fee)
            # Rent from checking, a transfer to savings, and interest on savings.
            bank.append(
                f'{year}-{month:02d}-01 * "Landlord" "Rent"\n'
                "  Assets:Bank:Checking  -1800.00 USD\n"
                "  Expenses:Home:Rent\n"
            )
            post("Assets:Bank:Checking", Decimal("-1800.00"))
            saved = _money(rng, 200, 600)
            bank.append(
                f'{year}-{month:02d}-16 * "Transfer to savings"\n'
                f"  Assets:Bank:Savings     {saved} USD\n"
                f"  Assets:Bank:Checking   -{saved} USD\n"
            )
            post("Assets:Bank:Checking", -saved)
            post("Assets:Bank:Savings", saved)
            interest = _money(rng, 1, 9)
            bank.append(
                f'{year}-{month:02d}-28 * "Bank" "Interest"\n  Assets:Bank:Savings  {interest} USD\n  Income:Interest\n'
            )
            post("Assets:Bank:Savings", interest)
            # The broker: fund it, buy at a total cost, sell some at `{}`, and receive dividends.
            price = (price * Decimal(rng.randint(95, 106)) / 100).quantize(CENT)
            misc.append(f"{year}-{month:02d}-27 price VTI  {price} USD\n")
            if month % 3 == 1:
                bank.append(
                    f'{year}-{month:02d}-03 * "Fund brokerage"\n'
                    "  Assets:Bank:Checking   -1000.00 USD\n"
                    "  Assets:Broker:Cash      1000.00 USD\n"
                )
                post("Assets:Bank:Checking", Decimal("-1000.00"))
                units = 4
                total = (price * units).quantize(CENT)
                broker.append(
                    f'{year}-{month:02d}-05 * "Buy VTI"\n'
                    f"  Assets:Broker:VTI   {units} VTI {{{{{total} USD}}}}\n"
                    f"  Assets:Broker:Cash  -{total} USD\n"
                )
                lots.append((units, total / units))
            if month % 6 == 0 and sum(u for u, _ in lots) >= 3:
                broker.append(
                    f'{year}-{month:02d}-20 * "Sell VTI"\n'
                    f"  Assets:Broker:VTI   -3 VTI {{}} @ {price} USD\n"
                    f"  Assets:Broker:Cash   {(price * 3).quantize(CENT)} USD\n"
                    "  Income:Gains\n"
                )
                left = 3
                while left:
                    units, cost = lots[0]
                    take = min(units, left)
                    left -= take
                    lots[0] = (units - take, cost)
                    if not lots[0][0]:
                        lots.pop(0)
            if month % 3 == 0:
                broker.append(
                    f'{year}-{month:02d}-28 * "VTI" "Dividend"\n  Income:Dividends  -{_money(rng, 5, 20)} USD\n'
                    "  Assets:Broker:Cash\n"
                )
            # Monthly balance assertions on the first of the next month.
            nxt = date(year + (month == 12), month % 12 + 1, 1)
            for account in ("Assets:Bank:Checking", "Assets:Bank:Savings", "Liabilities:CC:Visa"):
                misc.append(f"{nxt} balance {account}  {balances[account]} USD\n")
            if month == 6:
                misc.append(f'{year}-{month:02d}-30 note Assets:Bank:Checking "Called about a fee"\n')

    # A trip after the last balance assertion, tagged with a pushtag block, as some importers and people write them.
    trip = (
        "pushtag #trip\n"
        + "".join(
            f'2025-01-{d:02d} * "Hotel" "Room"\n'
            f"  Liabilities:CC:Visa  -{_money(rng, 90, 200)} USD\n  Expenses:Travel\n\n"
            for d in (10, 11, 12)
        )
        + "poptag #trip\n"
    )
    return {
        "main.beancount": MAIN,
        "accounts.beancount": ACCOUNTS,
        "db.bdb": "".join(
            f'include "import/{name}.bdb"\n' for name in ("card", "bank", "broker", "payroll", "misc", "trip")
        ),
        "import/card.bdb": "\n".join(card),
        "import/bank.bdb": "\n".join(bank),
        "import/broker.bdb": "\n".join(broker),
        "import/payroll.bdb": "\n".join(payroll),
        "import/misc.bdb": "\n".join(misc),
        "import/trip.bdb": trip,
    }
