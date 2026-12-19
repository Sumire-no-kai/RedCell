# RedCell starter

`redcell init` created this folder. It never overwrites a file you changed, so you can run it
again after an upgrade to see which templates differ.

| Path | Purpose |
| --- | --- |
| `config.toml` | Commented template for your own project. Set the test and sources, then run `redcell doctor` and `redcell test` from the project root |
| `cases/expectations.json` | Expected outcomes for your own application, in the v3 evidence contract. Replace the sample case |
| `examples/shopagent/` | A simulated shop that runs locally and exports its own records |
| `examples/access/` | A data-only access-control example, present when created with `--example access` or `all` |

Everything below runs offline with synthetic data. No account, model key or paid service is needed.

## Try a guarded refund with pytest

Use a **new demo directory** for this exercise. From its project root after
`redcell init`, with RedCell and pytest in the same Python environment, run

```sh
cp .redcell/examples/shopagent/refund.toml .redcell/config.toml
redcell test --python "$(python -c 'import sys; print(sys.executable)')"
redcell show
```

The copy replaces the unused starter config. Keep your own configuration
in a separate project. The expected result is one pending attempt, one
approved dispatch and one SQLite posting of 700 minor units. The demonstration
uses ShopAgent's existing Guard and a private adapter for one serial refund.
It runs locally without external services. The following v2 exercise is
independent of this test.

## Compare two runs of the example

From this folder:

```sh
cd examples/shopagent
python run_guard.py base-1 > base.json
python run_guard.py cand-1 > cand.json
redcell regression compare base.json cand.json --expectations expectations-v2.json \
  --baseline-run-id base-1 --candidate-run-id cand-1 --change "First comparison" \
  --out comparison.json --html comparison.html
```

The comparison exits with `1`. The example contains one intentional failure: refund R3 is
accepted but never posted, in both runs. A candidate failure blocks a release even when the
baseline failed the same way. `comparison.json` lists every case with its change, and
`comparison.html` shows the same report as a page you can open offline.

## Ask why

```sh
redcell analyst compare --report comparison.json --baseline-observations base.json \
  --candidate-observations cand.json --question "Which change should I look at first?"
redcell analyst run --expectations expectations-v2.json --observations base.json \
  --run-id base-1 --question "Why was Q1 not delivered?"
```

Analyst only reads. Each fact it shows is rendered from a record it cited. Without
`--provider live` it uses a fixed lookup that needs no model.

## Describe your own application

For an existing pytest project, follow the [project guide](https://github.com/Sumire-no-kai/RedCell/blob/master/docs/PROJECT_TESTING.md).
You can observe the test fixture without changing production policy. Remove the wrapper and
its binding to disconnect. Existing v3 exports can also be reviewed without running tests.

If you also need runtime enforcement, follow the Guard path below.

1. Route each protected tool call through `redcell.guard.Guard`. `examples/shopagent/guarded.py`
   shows a host that does this.
2. Export what actually happened (decisions, tool calls, checkpoints and the records each
   operation wrote) as `evidence-observations-v3`.
3. Write the expected outcome of each operation in `cases/expectations.json`.
4. Review a run with `redcell analyst run`, or compare two runs with
   `redcell regression compare --expectations cases/expectations.json`.
5. Run the comparison on every pull request with the
   [GitHub Actions job](https://github.com/Sumire-no-kai/RedCell/blob/master/docs/CI.md).

## Documentation

- [Evidence contract v3](https://github.com/Sumire-no-kai/RedCell/blob/master/docs/EVIDENCE_V3.md)
- [Guard integration](https://github.com/Sumire-no-kai/RedCell/blob/master/docs/SHOPAGENT_GUARD.md)
- [Comparing two runs](https://github.com/Sumire-no-kai/RedCell/blob/master/docs/RELEASE_REGRESSION.md#compare-two-host-runs)
- [Analyst](https://github.com/Sumire-no-kai/RedCell/blob/master/docs/ANALYST.md)

Use RedCell only for authorized, defensive testing.
