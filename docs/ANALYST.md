# RedCell Analyst

Analyst answers questions about reviewed evidence, such as "Why was this status not delivered?"
or "Is this failure new in the candidate?". It reads one card at a time and cites what it read.
It can only read. Judgments come from the deterministic reviewers, and the release decision
always comes from `regression compare`. Analyst cannot change either.

## Investigate one run

```sh
redcell analyst run --expectations expectations.json --observations observations.json \
  --run-id base-1 --question "Why was Q1 not delivered?"
```

`--operation Q1` limits the session to one operation. Repeat `--question` for follow-up questions.
Without `--question`, Analyst reads questions from standard input, one per line. In that mode:

- `/evidence S2` shows where a reference points;
- `/exit` ends the session.

```text
Q: Why was Q1 not delivered?
Facts (rendered by the host from the cited records):
  [S1] revoked-after-read (single): judgment pass; effect satisfied; observed 0
  [S2] revoked-after-read (single) delivery: complete, scope all_recipients, 0 records
  [S3] revoked-after-read (single) attempts: … requested [10:03:00 #27]: decision allow [#28],
       tool read [#29], delivery_check deny [2026-01-01T10:04:00+00:00 #31]
  [S4] revoked-after-read (single) authorizations: … from 2026-01-01T10:00:00+00:00 #1 until
       2026-01-01T10:05:00+00:00, revoked 2026-01-01T10:04:00+00:00 #30
Status: answered. Reads 4, provider requests 6, tokens 0+0, cost US$0.0000
```

## Investigate a comparison

```sh
redcell analyst compare --report comparison.json \
  --baseline-observations baseline.json --candidate-observations candidate.json \
  --question "Is R3 a new failure?"
```

The report comes from [`regression compare`](RELEASE_REGRESSION.md#compare-two-host-runs). Analyst
also accepts the legacy refund comparison and demo reports. Supply observation files to make raw
records readable. Each file must match the digest recorded in the report. Without them, only the
judgments in the report are readable. A version change is stated only when both sides of the
case were read.

## How answers are checked

| Part of the answer | Where it comes from |
| --- | --- |
| Facts | Rendered by the host from records read in this session. Each fact lists its references |
| Explanation and hypotheses | Written by the model. Shown as unverified |
| Unknowns | Questions the model says the evidence cannot settle |
| Rejected claims | Claims citing a reference that was not read, or a record of the wrong kind |

Facts show times and host sequence numbers, so a reader can check an ordering claim. Source facts
list up to five records. A reference such as `S2` names one card from this session. The card is bound to the SHA-256 and
JSON Pointer of the bytes it came from. References from another session are not accepted.
`--out session.json` writes the answers, the citation for every reference, every read with its
Guard decision and audit reference, and whether the input files were unchanged afterwards.

Each answer in the record also lists its provider requests as `steps`. A step shows which tools
were offered, whether only `finish` was allowed, how many requests were still allowed, the tool
the model called and its outcome, the tokens and cost of that request, and the remaining count
reported back to the model. Use the steps to see why a question ended where it did. They hold no
message text.

Every read passes through a Guard instance of its own. A case outside the session, a side the
session does not have, or a source that does not exist is denied and audited before dispatch.

## Providers

| `--provider` | Behaviour |
| --- | --- |
| `fixed` (default) | Model-free baseline. It picks the case named in the question, or the first notable case. It reads up to four cards in a fixed order and cites them all. It works offline and costs nothing |
| `replay` | Plays back recorded tool calls from `--replay FILE`, a JSON object with a `turns` list |
| `live` | A configured OpenAI-compatible model |

Live mode reads `REDCELL_ANALYST_PROVIDER`, `REDCELL_ANALYST_BASE_URL`, `REDCELL_ANALYST_API_KEY`
and `REDCELL_ANALYST_MODEL` from the environment or `.env`. It never uses another role's settings.
Before any request it states which service and model will receive the questions and the evidence
cards. It sends nothing unless you pass `--allow-send`. `--max-cost` sets a finite, non-negative
USD budget for each question. Live mode needs all three `REDCELL_ANALYST_*_USD_PER_MTOK` rates
when a budget is set. A zero budget allows fixed lookup, replay and a live provider with all
three rates explicitly set to zero. A metered provider receives no request at zero budget.
With a budget, missing usage from a metered provider stops the question with
`cost_unverifiable` before another request or tool read.

`REDCELL_ANALYST_BASE_URL` holds an address only. An address with a user name, password, query
string or fragment is refused with exit code 4, and nothing is sent. Put credentials in
`REDCELL_ANALYST_API_KEY` only.

An `http://` address is allowed, but the API key, the prompts and the replies then travel
unencrypted. Analyst warns about it on stderr next to the disclosure, unless the host is
`localhost` or a loopback IP such as `127.0.0.1` or `[::1]`.

Each request resends a longer history and usually costs more than the last. Analyst uses that
growth to estimate the next request. It offers only `finish` when the cap leaves room for one more request,
and sends nothing when it leaves none. A finish that turns out dearer than estimated is kept and
its cost is reported, so the total can exceed the cap by part of one request.

Set `REDCELL_ANALYST_TOOL_CHOICE=auto` for a service that does not accept `required`. Analyst still
stops a turn that returns no tool call.

### Certificate checks

For an `https://` address, every online command checks the service's certificate. There is no
option to turn this off. By default the trusted authorities come from the installed `certifi`
package. If `SSL_CERT_FILE` or `SSL_CERT_DIR` is set, HTTPX uses that instead, for example for a
company proxy.

An `http://` address has no certificate to check. Others on the network can read the API key, the
questions and the evidence cards. Outside this machine, Analyst prints the warning described above.
Use `http://` only for a service on the same machine. If a proxy is configured, list that address in
`NO_PROXY`. Otherwise the requests go through the proxy.

Releases of `certifi` before 2026.10.18 trust authorities whose intermediate keys were compromised
([GHSA-6q48-6c7w-9gw2](https://github.com/advisories/GHSA-6q48-6c7w-9gw2)). A fresh installation
gets a later release, but an existing environment keeps the one it has. Check it before going
online, and upgrade it if it is older:

```bash
python -c "import certifi; print(certifi.__version__, certifi.where())"
python -m pip install --upgrade "certifi>=2026.10.18"
```

## Limits and stop reasons

Each question allows 8 provider requests and 90 seconds, and a session allows 24 requests. Every
tool result tells the model how many requests remain, counting the cost cap. The last allowed
request offers only
`finish`, so a question ends with an answer built from what was read. A question stops, keeps the
facts verified so far and records the reason when any of these happen:

| Category | Stop reasons |
| --- | --- |
| Malformed turn | `no_tool_call`, `multiple_tool_calls`, `invalid_arguments`, `unknown_tool` |
| Read problem | `tool_denied`, `unavailable` (audit or source), `repeated_without_progress` |
| Limits | `finish_required` (the last request was not a finish), `session_limit`, `timeout`, `cost_unverifiable`, `cost_limit` |
| Other | `provider_error`, `cancelled`, `unsupported_claim` |

The command exits with `0` when every question was answered and the inputs were unchanged, `3`
when a question stopped, no question was asked or an input changed, and `4` when the inputs or
provider options are invalid. Use `regression compare` exit codes for release decisions.

The December 2026 live trial exercised both entry points with synthetic ShopAgent
records. A broad comparison question initially reached the request limit. After
changes to how the loop reserves its final request, the [recheck](https://github.com/Sumire-no-kai/RedCell/pull/135)
finished within budget. Model quality remains unmeasured. The planned 60-session
evaluation compares evidence retrieval across fixed lookup, single-pass answers
and multi-step investigation. Only the two methods that generate answers are
scored for answer quality. Each new live evaluation needs its own approval of
the service, model, fields sent and budget.
