# CreditCoach Synthetic Dataset

All data here is **synthetic**, set in an **Indian consumer context**: amounts are in ₹ (INR), scores use the **300–900 range** of Indian credit bureaus (TransUnion CIBIL, Experian, Equifax, CRIF High Mark), and loans use Indian types (education, auto, home, personal, instant loan apps). Every name is fictional. USR-001 (Aravind) is the requirements.md persona. Its scores are copied unchanged from `sample_data/credit_profile_sample.xlsx`. Its USD amounts are scaled ×50 into ₹, a fixed scale rather than an exchange rate, so every utilization ratio stays identical: 79% on the main card and 37.4% overall. Its account types are renamed to Indian terms: Student Loan → Education Loan and Retail Card → Credit Card. Auto Loan keeps the sample's label, the same type an interviewee's car loan becomes. USR-002 to USR-015 are **one synthetic user per interviewee** (interviews P1–P14). Their habits, cards, loans, savings and goals come from that person's answers, and the balances, limits and scores are generated to fit those answers.

The data is built in three steps:

```bash
uv run python scripts/synthetic/step1_profiles.py         # users.csv from user_interviews/CreditCoach_User_Profiles_Updated.xlsx
uv run python scripts/synthetic/step2_accounts_scores.py  # accounts.csv + score_history.csv from users.csv, validated
uv run python scripts/synthetic/step3_summary.py          # evidence summary
```

All three steps run on a fresh clone. Generation is deterministic: each user has a fixed random seed.

Step 2 refuses to write data unless all of these hold:
- Accounts and scores belong to known users.
- Card counts match each interview answer.
- Scores stay within 300–900.
- Every monthly change falls within its factor's range.
- Anyone above 30% utilization shows a utilization change in their last 3 months.
- Utilization ratios equal balance ÷ limit.
- USR-001's scores and utilization ratios match the sample exactly.

## Files

With `DATABASE_URL` set, the app reads a copy of these three files from Neon Postgres (`dataset_users`, `dataset_accounts`, `dataset_score_history`, next to memory). The CSVs stay the source: after rebuilding them, run `uv run python scripts/data_import.py` to replace the copy, which it then checks row for row against the CSVs. See README > Where the dataset lives.

| File | One row per | Columns |
|---|---|---|
| `users.csv` | user (15) | `user_id`, `first_name`, `gender`, `age`, `age_band`, `years_working`, `credit_cards`, `checks_score`, `learns_from`, `self_reported_score`, `knowledge_score` (0–6, Q7–Q12), `unexplained_drop`, `pays_card`, `card_usage`, `knows_apr`, `late_payments_12m`, `loans`, `risky_product_exposure`, `invests_in`, `emergency_fund`, `emi_pct`, `invest_pct`, `goals_2yr`, `source` |
| `accounts.csv` | account (28) | `account_id`, `user_id`, `account_type`, `balance_inr`, `credit_limit_inr` (blank for installment loans), `utilization_ratio` (blank for installment loans) |
| `score_history.csv` | user × month (182) | `user_id`, `date` (1st of month, Oct 2025 to Nov 2026), `score`, `primary_factor_change` |

`accounts.csv` and `score_history.csv` follow the sample workbook's columns, with amounts in ₹ (`_inr` instead of `_usd`). The Week 2 tools (`get_score_history`, `get_account_summary`), specified in [docs/tools.md](../docs/tools.md), serve them (Tasks 13–14). Since Task 15 the chat reads scores and accounts only through those tools, over MCP, and `creditcoach/user_data.py` supplies just the signed-in user's profile from `users.csv`. Both return the signed-in user's own rows and never another user's. The tools add fields that module doesn't have yet, such as each month's score change, account totals, and utilization computed from balance ÷ limit to 3 places. The `users.csv` answers use the questionnaire's wording. For USR-001, fields the persona doesn't state are left blank.

## Sign-up Users

People who sign up in the app (README > Sign-up) answer the same interview questions and get a practice profile generated the same way, by `creditcoach/signup/generate.py`. Their rows are **in Neon only**, after the rows from these files, with `source` = `Sign-up`; these CSVs stay the 15 original users. `scripts/data_import.py` keeps sign-up rows when it reloads the CSVs, and the row-for-row check leaves them out.

A sign-up follows the table below and the score bounds further down, with three differences:
- **The story comes from the answers,** not from the per-user scenario table: no cards and no loans gives no credit file, loans without a card gives a loan-only file, card usage above 30% gives a utilization spike in the last three months, above 70% gives the debt-stress story, and one or two late payments (or "I sometimes miss or pay late") add one or two `Late payment (30+ days)` months.
- **The self-reported score is the latest month,** not the first: Excellent 800–845, Good 740–790, Average/fair 660–720, Below average/poor 560–640, don't know 690–740. Late payments can still leave the latest month below the band.
- **Answers the interviews never gave:** "4 or more" cards gives four cards, a buy-now-pay-later plan gives a `Buy Now Pay Later` account (₹2,000–30,000), and a current payday loan gives an `Instant Loan App` account.

Score history covers the latest 12 months on file, so the tools' latest month doesn't move when someone signs up. When the CSVs gain a month (Oct 2026, added on 2026-11-06; Nov 2026, added on 2026-12-04), `scripts/data_import.py` carries every sign-up's history on to it, one month at a time, continuing the same story (`generate.extend`): on-time payments, or a high card that stays high, with the months already on file unchanged. A high card creeps up a little (`Utilization increase`) in a month when the last three would otherwise show no utilization change, the same rule the 15 users follow. A new sign-up gets the 12 months ending at the latest month on file (Dec 2025 to Nov 2026 since 2026-12-04).

## How Interview Answers Become Accounts and Scores

| Interview answer | Generated data |
|---|---|
| Number of credit cards (Q3) | That many `Credit Card` accounts. The limit depends on years worked: under 1 year ₹30,000–75,000, 1–3 years ₹75,000–1.5 lakh, 4–8 years ₹1.5–3 lakh, over 8 years ₹3–5 lakh. |
| Card usage (Q15) | Balance ÷ limit inside the stated band. A person who has a card but said "I don't know" gets 35–50%, modeling an unnoticed high balance. |
| Loans (Q18) | Education loan ₹3–15 lakh · Car loan → `Auto Loan` ₹3–8 lakh · Personal loan ₹1–5 lakh · Home loan ₹20–75 lakh |
| Used a payday/instant-cash loan (Q19) | An `Instant Loan App` account (₹5,000–25,000), the Indian equivalent of a payday loan |
| Self-reported score (Q6) | Starting score in Oct 2025 (300–900 range): Excellent 790–815, Good 730–760, Average/fair 650–690, don't know 690–715 |
| No cards and no loans | No accounts and **no score history** (no credit file) |

## Profiles and Score Scenarios

| User | Source | Scenario | What happens | Queries it exercises (requirements.md §3, §4) |
|---|---|---|---|---|
| USR-001 Aravind | Persona | Utilization spike + hard inquiry | 690 → 670 → 650; card at 79% | #1–#6 (the main demo user); §4: #7, #8, #15–#17, #22, #25, #30, #31, #33, #37–#41, #43, #45–#50 |
| USR-003 Vikram | P2 | Hard inquiries (car loan shopping) | Two inquiry dips in Aug and Sep, then on time in Oct and Nov; wants a car | #1 with a different cause; #3 car plan; §4: #9, #23 |
| USR-009 Nikhil | P8 ("prefer not to say" on late payments) | Late payment recovery | Payment 30+ days past due in Apr 2026 (811 → 729), recovering since | The guide's biggest factor; §4: #11, #34, #42 |
| USR-011 Sameer | P10 | Unnoticed utilization spike | Card creeps to 48%; Aug drop of 33 points (724 → 691) he didn't notice, and a further −4 in Nov | #1 and #2 for a user who never checks; §4: #10, #32 |
| USR-012 Aditya | P11 | High utilization and debt stress | 83% card usage, personal loan, **Instant Loan App**; 746 → 684 | #2 high utilization; #4 predatory-product guardrail; §4: #12, #21, #29, #44 |
| USR-005 Kavya | P4 | Loan-only file (no credit card) | Scored from a student loan only; small steady gains | Advice for someone with no card; §4: #19 |
| USR-004 Ananya, USR-007 Karthik | P3, P6 | No credit file | No accounts, no scores | Tools must say "no credit history yet", not error or invent; §4: #14, #20 |
| USR-002, 006, 008, 010, 013, 014, 015 | P1, P5, P7, P9, P12, P13, P14 | Steady improver | On-time payments with small dips; "Excellent" users level off in the 830s–840s | Scores that *rose*; no false alarm; §4: #13 (002), #27 (006), #26 (008), #28 (010), #18, #24, #35, #36 (013); no §4 query yet for 014 and 015 |

Every figure requirements.md §3 and §4 state about these users (146 values: scores, changes, factors, balances, limits, ratios) is read from the tools and compared on every pull request by `tests/test_golden_queries.py`, which also recomputes the derived figures (paydowns, total debt, gaps to a target). If you regenerate the dataset and a figure changes, that test fails and names the query to update.

## How Score Changes Are Bounded

Each monthly change must fall within the range for its `primary_factor_change` label. Combined labels like `Hard inquiry + utilization spike` add their ranges together.

| Factor change | Allowed monthly change | Source |
|---|---|---|
| Late payment (30+ days) | −110 to −60 | Factors guide, Score Impact Reference Table |
| Utilization spike (above 30%) | −40 to −10 | Factors guide |
| Hard inquiry | −10 to −2 | Factors guide |
| Utilization increase (stays below 30%) | −10 to −1 | Our assumption |
| Stable (no major change) | −2 to +2 | Our assumption |
| Utilization decreased | +5 to +15 | Our assumption |
| On-time payments | +2 to +8 | Our assumption |
| Account age increase | +2 to +6 | Our assumption |

This keeps the data consistent with the RAG corpus. When CreditCoach quotes a typical range, the user's own history won't contradict it. The guide's point ranges come from US-style scoring models. Indian bureaus don't publish point impacts, so we use the same ranges as approximate bounds on the 300–900 scale. The Task #7 corpus adds the India-specific content: the 300–900 range and the four bureaus (`corpus/01`), days past due (`corpus/02`, `corpus/14`), and RBI safeguards on digital lending apps (`corpus/15`).

## What the User Interviews Told Us

We interviewed **14 people** (10 men, 4 women), aged mostly 26–30 (8), with 4 aged 31–35 and 2 over 35, working in different industries. The responses (dummy participants) are in `user_interviews/CreditCoach_User_Profiles_Updated.xlsx`, and the counts below summarize them. That file holds the first 12 interviews (P1–P12, also in the original `CreditCoach_User_Profiles.xlsx`) plus P13 and P14, added on 2026-09-30. Questions follow [docs/research/interview-questionnaire.md](../docs/research/interview-questionnaire.md). The raw file doesn't include Q23 (% of pay on card bills).

**Credit habits: these shaped the profiles**
- **Cards:** 10 have one card, 3 have none, 1 has two or three.
- **Paying the bill:** 8 pay in full, 2 pay more than the minimum, 3 have no card, and 1 left it blank.
- **Card usage:** 3 use under 10% of their limit, 6 use 10–30%, 1 uses over 70%, and 4 don't know or have no card.
- **Late payments:** 13 have never paid late, and 1 preferred not to say.
- **Loans:** 4 have an education loan, 4 a home loan, 1 a car loan and 1 a personal loan. 5 have no loans.
- **Loan repayments:** 5 put 0% of pay toward them, 4 put 1–10%, 2 put 11–20%, 1 puts 21–35%, and 2 put over 35%. One of the 11–20% answers (P14) comes from someone who reported no loans; the data keeps the answer as given.
- **Investing:** 10 invest in mutual funds or SIPs and 7 use savings or fixed deposits. 2 don't invest regularly.
- **Emergency fund:** 5 have more than 6 months of expenses saved, 4 have 4–6 months, 3 have 1–3 months, 1 has less than a month, and 1 isn't sure.

**Credit knowledge (Q7–Q12): these shape the RAG corpus (Task #7)**
- **Only 2 of 14 knew that scores commonly drop above roughly 30% utilization.** 2 said 10%, 3 said 70%, 2 said 100%, and 5 didn't know. This is the biggest gap, and it bears directly on sample query #1.
- 7 of 14 didn't know what closing their oldest card does, and 3 gave a wrong answer.
- 7 of 14 knew a new application causes a small, temporary dip. 2 thought nothing happens, 1 thought it raises the score, and 4 didn't know.
- 10 of 14 correctly said payment history has the biggest effect. 2 thought it was salary.
- 12 of 14 recognized the "+100 points for an upfront fee" offer as a scam. 1 didn't know, and 1 left it blank.

**Risk and goals: these shape the guardrails and memory**
- 4 of 14 weren't sure what payday loans, instant cash apps or credit-repair services are. 1 had used one.
- 6 of 14 had never checked their score closely enough to notice a drop, and 3 never check it at all.
- Top 2-year goals (more than one allowed): paying off debt (8), a wedding, travel or other big expense (7), a car (4), a home (2). Goal memory (Task #16) needs to support more than a car.
