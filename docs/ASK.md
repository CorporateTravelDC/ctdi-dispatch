# Ask (the runner's DISP drawer)

The Ask bar is the question box in the dispatch runner's DISP drawer. It answers from the local dispatch spine:
plain data first, then the local model's phrasing of it. This page is the one reference for what it does, what it
will not do, and where each part lives. Rebuilt in phases P0 to P5 (2026-11-03 to 2026-12-03).

| Phase | What | Where | State |
|---|---|---|---|
| P0 | signed persona + signed glossary rules in every Ask prompt; retired model names out | `src/runner/main.py` `_ask_system_prompt`, `common/personas.py` | live (2ee1c353) |
| P1 | router: only the named topics are fetched; facts before the model; first-token fallback; per-drawer history; `/api/ask/capabilities` | `src/common/ask_intents.py`, `/api/ask` | live (2fde6f33) |
| P2 | flight lookups (plan, last position, gate/baggage, ETA on request) | `ask_intents.flight_facts`, `_ask_flight` | live (2fde6f33) |
| P3 | `useAsk` hook and answer cards (the flight card) | `frontend/src/hooks/useAsk.js`, `components/AnswerCard.jsx` | 2026-12-03 |
| P4 | "watch <flight>" proposes a watch add the operator confirms | `ask_intents.watch_proposal`, drawer `ProposalConfirm` | live (2fde6f33) |
| P5 | this page | `docs/ASK.md` | 2026-12-03 |

## Who can use it

`/api/ask`, `/api/ask/capabilities` and `/api/chat/history` answer only a trusted caller (`_ask_allowed` =
`_is_trusted`: the tailnet or the LAN). Anyone else gets 404, before any fetch or model call. The public demo refuses
`/api/ask` (403) and never makes a live lookup. The per-user grants decided on 2026-11-03 (`ask`, `ask.lookup`,
`ask.ladd`, `ask.model`, bound to user, pass, device and device trust) are **not built**; today the gate is the
network trust check alone.

## A question, start to finish

1. **Route** (`ask_intents.route`). The question is matched against the topic patterns: `cps` (HEMS go/no-go),
   `weather`, `tfr`, `feeds`, `alerts`, `notam`, `amtrak`, `brief`. Only the named topics are fetched; a question
   that names none (a general question) fetches all eight. A flight number (`UA 1234` or `UAL1234`, known carriers
   only) adds a flight lookup; "ETA" and "watch" words set the ETA and watch flags.
2. **Fetch.** Topics come from dispatch-web with the runner's own read token. A flight comes from four
   dispatch-web reads made server-side with the runner's T1 token and the caller's withheld pass, never the
   caller's own authorization: the FDPS plan, the SWIM last leg, the gate/baggage assignments, and the watchlist
   (only when an ETA or a watch was asked for). Each answer is screened by dispatch-web for that pass.
3. **Stream** (server-sent events, in this order):

   | event | carries |
   |---|---|
   | `meta` | the routed intents, flags and the model in use |
   | `notice` | e.g. a refused `/model` name and the model used instead |
   | `card` | an answer card (P3). Kind `flight`: `title`, `available`, `rows` of `{label, value, source, status?}`, or `empty` ("No aircraft available") |
   | `fact` | one plain-data line. A flight's lines carry `group: "flight"`; the drawer hides them behind the card, which holds the same data |
   | `text` | the model's phrasing, streamed |
   | `fallback` | no model text within `ASK_FIRST_TOKEN_S` (default 110 s) or no model: the facts stand as the answer |
   | `proposal` | a watch add to confirm (P4) |
   | `done` / `error` | end of answer |

4. **Store.** The exchange is saved to this drawer's history (`chat_messages.session`, migration 0094) with the
   `/model` directive stripped and every flight number replaced by `[flight]`. A flight answer is not stored: the
   row says `[flight answer: not stored]`.

## The rules every answer keeps

These come from the signed glossary rules, which are in every Ask prompt, and are enforced in code before the
model sees anything:

- **No tail, no hex.** Flight facts and the flight card never carry a registration or an ICAO address, even when a
  source returned one (`tests/common/test_ask_intents.py`).
- **Withheld = unknown.** A withheld flight reads exactly like one that is not on file: one line, "No aircraft
  available", and an identical card. A watch the caller may not see is not even acknowledged.
- **ETA only on request.** No arrival time (FDPS arrival or watch ETA) unless the question asked for one. The watch
  ETA is SWIM only (destination-center TBFM, then TFMS, then FDPS); a meter-fix or descent-fix time names its fix
  and is never called an arrival.
- **Times** in UTC with ET beside them.
- **Gate and baggage** show their status (observed, provisional, conflicting) and source; unknown fields are left
  out. Airport boards (FIDS) give gate, terminal and baggage only.

## Answer cards (P3)

`common.ask_intents.flight_card` builds the flight card from the same values as the flight's fact lines, so a card
can never show more than the lines. Rows, in order when present: Route, Type, Status, Departure, Arrival (FDPS;
only when asked), Leg of, Note, Last position (with its source), Departure gate, Arrival terminal, Arrival gate,
Baggage belt (each with status and source), and the watch ETA or fix time (only when asked). The drawer renders it
with `AnswerCard.jsx`: a status chip per assignment (observed green, provisional amber, conflicting red) and the
source beside each value. `GET /api/ask/capabilities` lists the card kinds the stream can carry (`"cards":
["flight"]`).

The drawer's request logic lives in `useAsk` (`frontend/src/hooks/useAsk.js`): history and capabilities on open,
one POST per question, the event handling (`applyEvent`) and clearing. `DispatchDrawer.jsx` only renders.

## Models

`/model <name>` sets the model for this drawer session; `/model <name> <question>` for one question; `/model reset`
clears it. Only the chat persona and the short hot persona are accepted (`_ask_models`); report personas
(ops-brief and the other long-lane ones) are refused with a notice. The model runs on the one llama.cpp service.

## Watch adds (P4)

"watch UA 1234" ends with a `proposal` when the flight is available, has a route and is not already watched. The
drawer's confirm card posts it to dispatch-web with **the operator's own admin token** from Settings;
dispatch-web enforces `watchlist.flight.add`. The runner never holds or forwards an admin token. Already watched:
a notice says so.

## Settings

| variable | default | effect |
|---|---|---|
| `ASK_FIRST_TOKEN_S` | 110 | seconds to wait for the model's first text before the facts stand alone (to be set from measured latency) |
| `OLLAMA_CHAT_MODEL` | `corporatetraveldc-pi5-chat` | the default model (name kept from the Ollama era; it resolves to the signed chat persona) |

## Not built

- The per-user, per-device grants (`ask`, `ask.lookup`, `ask.ladd`, `ask.model`) and the trusted-device classes.
- The "is DCA busy?" baseline endpoint (waits for measured escalation baselines).
- The demo model with a simulated LADD (Q-marks only) and the basic model for non-pass holders.
- Cards for other topics (weather, TFR, train): they stay plain fact lines.

## Tests

`tests/common/test_ask_intents.py` (router, flight facts, cards, proposals), `tests/runner/test_ask_routed.py`
(stream order, card before facts, history, models, fallback, capabilities, service-token reads),
`tests/runner/test_ask_prompt.py` (persona, rules, front-end wiring).
