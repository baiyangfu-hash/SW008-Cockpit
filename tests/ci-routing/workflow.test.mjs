// Offline routing tests. Conditions, labels, dependencies and output bindings come
// from the workflow. Hosted job results and action outputs are input fixtures.
import assert from "node:assert/strict";
import { spawnSync } from "node:child_process";
import { readFileSync } from "node:fs";
import { test } from "node:test";
import { data, Evaluator, Lexer, Parser } from "@actions/expressions";
import { truthy } from "@actions/expressions/result";
import { parse } from "yaml";

const workflows = new URL("../../.github/workflows/", import.meta.url);
const readWorkflow = name => parse(readFileSync(new URL(name, workflows), "utf8"));
const { jobs } = readWorkflow("standalone.yml");
const quality = "quality-hygiene-gate";
const freeze = "protection-input";
const protection = "protection";
const wheel = "windows-installed-wheel";
const handoff = "validate-wheel-handoff";
const desktop = "personal-windows-delivery";
const luna = "luna-qualification";
const repo = "owner/cockpit";
const sha = "ab".repeat(20);
const previous = "cd".repeat(20);
const pr = { event_name: "pull_request", event: { pull_request: { title: "Fix", head: { repo: { full_name: repo } } } } };
const formal = { event_name: "workflow_dispatch", inputs: { windows_delivery: true, windows_upgrade: true } };
const recheck = { event_name: "workflow_dispatch", inputs: { luna_recheck_run_id: "123" } };
const reuseOutputs = { product_commit: previous, test_commit: sha, wheel_artifact_id: "42", wheel_run_id: "123" };
const freshOutputs = { revision: { sha }, "accepted-wheel": { "artifact-id": "42" } };

function expression(source, context, status = {}) {
  const functions = new Map(Object.entries({ always: true, cancelled: false, success: true, ...status })
    .map(([name, value]) => [name, { name, minArgs: 0, maxArgs: 0, call: () => new data.BooleanData(value) }]));
  const tokens = new Lexer(source).lex().tokens;
  const ast = new Parser(tokens, Object.keys(context), [...functions.values()]).parse();
  return new Evaluator(ast, JSON.parse(JSON.stringify(context), data.reviver), functions).evaluate();
}

function unwrap(value) {
  return value.trim().replace(/^\$\{\{\s*|\s*\}\}$/g, "");
}

function condition(value, context, success, cancelled) {
  const source = unwrap(value ?? "success()");
  // Actions inserts success() for an if without a status-check function.
  if (!/\b(always|success|cancelled|failure)\s*\(/i.test(source) && !success) return false;
  return truthy(expression(source, context, { success, cancelled }));
}

function value(source, context) {
  if (!source.startsWith("${{")) return source;
  return expression(unwrap(source), context).coerceString();
}

function outputs(bindings, context) {
  return Object.fromEntries(Object.entries(bindings ?? {}).map(([key, source]) => [key, value(source, context)]));
}

function simulate(event, options = {}) {
  const github = { repository: repo, sha, run_id: "321", ...event };
  const pull = github.event?.pull_request;
  if (pull) github.event = { pull_request: { ...pull, head: { sha, ...pull.head } } };
  const base = { github, inputs: event.inputs ?? {} };
  const results = {}, labels = [], wheelSteps = [], calls = {};
  let cancelled = options.cancelled ?? false;
  function visit(id) {
    if (Object.hasOwn(results, id)) return results[id];
    const job = jobs[id];
    const needs = Object.fromEntries([job.needs ?? []].flat().map(key => {
      const upstream = visit(key);
      if (key === quality && Object.hasOwn(options, "receivedMode") && [handoff, desktop, luna].includes(id)) {
        return [key, { ...upstream, outputs: { ...upstream.outputs, acceptance_mode: options.receivedMode } }];
      }
      const changes = options.transmittedTo?.[id] ?? options.transmitted;
      if (key !== wheel || upstream.result !== "success" || !changes) return [key, upstream];
      // Affect only the published needs view, after all producer steps and outputs succeeded.
      const received = { ...upstream.outputs };
      for (const [name, replacement] of Object.entries(changes)) {
        if (replacement === null) delete received[name];
        else received[name] = replacement;
      }
      return [key, { result: upstream.result, outputs: received }];
    }));
    if (options.cancelAt === id) cancelled = true;
    const ctx = { ...base, needs, steps: {} };
    const success = Object.values(needs).every(n => n.result === "success") && !cancelled;
    if (!condition(job.if, ctx, success, cancelled)) {
      return results[id] = { result: "skipped", outputs: {} };
    }
    let result = options.results?.[id] ?? "success";
    if (job.uses) {
      calls[id] = outputs(job.with, ctx);
      const children = readWorkflow(job.uses.split("/").at(-1)).jobs;
      for (const child of Object.values(children)) labels.push([id, child["runs-on"]]);
    } else {
      const os = value(job["runs-on"], ctx);
      for (const group of job.strategy?.matrix.group ?? [null]) labels.push([group ? id + ":" + group : id, os]);
      if (id === handoff && result === "success") {
        assert.equal(os, "ubuntu-latest");
        assert.equal(job.steps.length, 1);
        const [step] = job.steps;
        assert.equal(step.shell, "bash");
        const env = { ...outputs(step.env, ctx), GITHUB_RUN_ID: github.run_id, PATH: "/usr/bin:/bin" };
        const validation = spawnSync("bash", ["--noprofile", "--norc", "-euo", "pipefail", "-c", step.run],
          { env, timeout: 2000, encoding: "utf8" });
        assert.ifError(validation.error);
        assert.ok([0, 1].includes(validation.status), validation.stderr);
        if (validation.status === 1) {
          assert.match(validation.stdout, /::error::/);
          result = "failure";
        }
      }
      if (id === wheel) {
        ctx.runner = { os: os.startsWith("windows") ? "Windows" : "Linux" };
        for (const step of job.steps) {
          if (!condition(step.if, ctx, result === "success", cancelled)) continue;
          wheelSteps.push(step.id ?? step.name ?? step.uses);
          if (["Reject incomplete acceptance prerequisites", "Require outputs for the accepted wheel"].includes(step.name)) {
            // Run only literal, offline refusal steps, never a hosted action or test.
            assert.match(step.run, /^echo "::error::[A-Za-z .-]+"\nexit 1\s*$/);
            assert.equal(spawnSync("bash", ["-c", step.run]).status, 1);
            result = "failure";
          }
          if (step.id === "recheck" && options.recheckFails) result = "failure";
          if (options.failedStep && step.name === options.failedStep) result = "failure";
          if (step.id) ctx.steps[step.id] = { outputs: (options.stepOutputs ?? freshOutputs)[step.id] ?? {} };
        }
      }
    }
    const emitted = outputs(job.outputs, ctx);
    if (id === freeze && result === "success") emitted.revision = options.revision ?? "source";
    if (id === quality && options.dropMode) delete emitted.acceptance_mode;
    return results[id] = { result, outputs: emitted };
  }
  for (const id of Object.keys(jobs)) visit(id);
  return { results, labels, wheelSteps, calls, windows: labels.filter(([, os]) => os.startsWith("windows")).map(([id]) => id) };
}

const windows = [freeze, protection + ":workspace", protection + ":workflow", wheel];
for (const [name, event, expected] of [
  ["ordinary PR", pr, windows],
  ["main push", { event_name: "push" }, windows],
  ["formal dispatch", formal, [...windows, desktop]],
  ["fresh Luna delivery", { event_name: "workflow_dispatch", inputs: { luna_trial: true } }, [...windows, desktop, luna]],
]) {
  test(name, () => {
    const run = simulate(event);
    assert.deepEqual(run.windows, expected);
    assert.equal(run.labels.filter(([id]) => id === quality).length, 1);
    assert.equal(run.results[wheel].result, "success");
    assert.equal(run.results[wheel].outputs.artifact_id, "42");
    assert.equal(run.results[wheel].outputs.product_commit, sha);
    assert.ok(run.wheelSteps.includes("Bind protection evidence to this run before installed acceptance"));
    assert.ok(run.wheelSteps.includes("Install outside source and verify CLI, QML, workspace reads, uninstall"));
    assert.equal(run.results["linux-ledger-boundary"].result, "success");
    if (event === formal) assert.ok(run.labels.some(([id, os]) => id === desktop && os === "ubuntu-latest"));
  });
}

for (const event of [pr, formal, recheck]) {
  for (const state of ["failure", "skipped", "cancelled", "missing-result", "missing-output"]) {
    test(event.event_name + JSON.stringify(event.inputs ?? {}) + " quality " + state, () => {
      const recorded = { "missing-output": "success", "missing-result": "" };
      const run = simulate(event, { results: { [quality]: recorded[state] ?? state }, dropMode: state === "missing-output" });
      assert.deepEqual(run.windows, []);
      assert.equal(run.results[wheel].result, "failure");
      assert.ok(!run.wheelSteps.includes("recheck") && !run.wheelSteps.includes("actions/checkout@v4"));
      assert.equal(run.results[wheel].outputs.artifact_id, "");
    });
  }
}

test("whole run cancelled before admission", () => {
  const run = simulate(formal, { cancelled: true });
  assert.deepEqual(run.windows, []);
  assert.equal(run.results[wheel].result, "failure");
});
test("frozen revision missing, or protection incomplete", () => {
  for (const opts of [{ revision: "" }, ...["skipped", "failure", "cancelled"].map(s => ({ results: { [protection]: s } }))]) {
    const run = simulate(formal, opts);
    assert.equal(run.results[wheel].result, "failure");
    assert.ok(!run.windows.includes(wheel) && !run.windows.includes(desktop));
  }
});
test("failed, cancelled or absent freeze never starts the shards or installed acceptance", () => {
  for (const state of ["failure", "cancelled", "skipped", ""]) {
    const run = simulate(formal, { results: { [freeze]: state } });
    assert.deepEqual(run.windows.filter(id => id !== freeze), []);
    assert.equal(run.results[wheel].result, "failure");
    assert.equal(run.results[desktop].result, "skipped");
  }
});
test("first-party delivery titles keep their desktop and optional Luna coverage", () => {
  for (const [title, required] of [
    ["[Windows] [Upgrade] candidate", [...windows, desktop]],
    ["[Windows] [Luna] candidate", [...windows, desktop, luna]],
  ]) {
    const event = { event_name: "pull_request", event: { pull_request: {
      title, head: { repo: { full_name: repo } } } } };
    assert.deepEqual(simulate(event).windows, required);
  }
});
for (const event of [recheck, { event_name: "pull_request", event: { pull_request: {
  title: "[Windows] [Luna-recheck 123] evidence", head: { repo: { full_name: repo } } } } }]) {
  test("verified reuse on " + event.event_name, () => {
    const run = simulate(event, { stepOutputs: { recheck: reuseOutputs } });
    assert.deepEqual(run.windows, [luna]);
    assert.equal(run.results[wheel].result, "success");
    assert.equal(run.results[wheel].outputs.wheel_run_id, "123");
    assert.ok(run.wheelSteps.includes("recheck"));
    const refused = simulate(event, { recheckFails: true, stepOutputs: {} });
    assert.deepEqual(refused.windows, []);
    assert.equal(refused.results[wheel].result, "failure");
  });
}
test("incomplete accepted outputs cannot unlock consumers", () => {
  for (const [event, supplied] of [[formal, { revision: { sha } }],
    [recheck, { recheck: { ...reuseOutputs, test_commit: "" } }]]) {
    const run = simulate(event, { stepOutputs: supplied });
    assert.equal(run.results[wheel].result, "failure");
    assert.ok(!run.windows.includes(luna) && !run.windows.includes(desktop));
  }
});

// Reduced job metadata from the linked run IDs (attempt 1). The audit bundle
// contains the original timestamps and runner labels. A failed gate must change
// the observed Windows schedule; successful routes must retain the same jobs.
const history = JSON.parse(readFileSync(new URL("history.json", import.meta.url), "utf8"));
const events = { "failed PR": pr, "ordinary PR": pr, "main push": { event_name: "push" }, "formal dispatch": formal };
for (const receipt of history) {
  test("recorded run " + receipt.id, () => {
    const run = simulate(events[receipt.scenario], { results: { [quality]: receipt.quality } });
    const scheduled = run.windows.map(name => {
      if (name === desktop) return desktop + " / windows-desktop";
      return name.replace(/^protection:(.*)$/, "protection ($1)");
    }).sort();
    if (receipt.quality === "success") assert.deepEqual(scheduled, receipt.windows);
    else {
      assert.equal(receipt.windows.length, 4);
      assert.deepEqual(scheduled, []);
      assert.equal(run.results[wheel].result, "failure");
    }
  });
}
test("cancellation between successful stages never starts later Windows work", () => {
  for (const [cancelAt, assigned] of [[freeze, []], [protection, [freeze]],
    [wheel, windows.slice(0, 3)], [desktop, windows]]) {
    const run = simulate(formal, { cancelAt });
    assert.deepEqual(run.windows, assigned);
    assert.equal(run.results[desktop].result, "skipped");
    assert.notEqual(run.results[luna].result, "success");
  }
});
test("Windows receiver failure with diagnostic outputs still blocks both consumers", () => {
  const run = simulate({ event_name: "workflow_dispatch", inputs: { luna_trial: true } }, {
    failedStep: "Install outside source and verify CLI, QML, workspace reads, uninstall" });
  assert.equal(run.results[wheel].result, "failure");
  assert.deepEqual(run.windows, windows);
});
test("a fork title cannot select first-party Luna reuse", () => {
  const event = { event_name: "pull_request", event: { pull_request: {
    title: "[Windows] [Luna-recheck 123]", head: { repo: { full_name: "fork/cockpit" } } } } };
  const run = simulate(event);
  assert.deepEqual(run.windows, windows);
  assert.ok(!run.wheelSteps.includes("recheck"));
});

const recheckPR = { event_name: "pull_request", event: { pull_request: {
  title: "[Windows] [Luna-recheck 123] evidence", head: { repo: { full_name: repo } } } } };

for (const [name, event] of [["manual", recheck], ["same-repository PR", recheckPR]]) {
  test(name + " recheck loses the published source run ID after wheel success", t => {
    const run = simulate(event, { stepOutputs: { recheck: reuseOutputs }, transmitted: { wheel_run_id: null } });
    assert.equal(run.results[wheel].result, "success");
    assert.equal(run.results[wheel].outputs.wheel_run_id, "123");
    t.diagnostic(JSON.stringify({ producer: run.results[wheel].result, emittedRun: "123", deliveredRun: null,
      receiver: run.results[handoff]?.result ?? "absent", desktop: run.results[desktop].result,
      luna: run.results[luna].result, windows: run.windows }));
    assert.deepEqual(run.windows, [], "a recheck must never fall through to desktop");
    assert.equal(run.results[handoff]?.result, "failure", "Linux must reject even if all consumers skip");
    assert.deepEqual(run.labels.filter(([id]) => id === handoff), [[handoff, "ubuntu-latest"]]);
    assert.equal(run.results[desktop].result, "skipped");
    assert.equal(run.results[luna].result, "skipped");
  });
}

test("Linux rejects missing or contradictory published IDs and SHAs under each mode", () => {
  for (const [event, stepOutputs, admitted, faults] of [
    [formal, freshOutputs, windows, [
      { artifact_id: null }, { artifact_id: "43" }, { product_commit: null }, { product_commit: previous },
      { wheel_run_id: "123" }, { test_commit: sha }, { accepted_identity: null }]],
    [recheck, { recheck: reuseOutputs }, [], [
      { artifact_id: null }, { artifact_id: "43" }, { product_commit: null }, { product_commit: sha },
      { test_commit: null }, { test_commit: previous }, { wheel_run_id: "321" },
      { wheel_run_id: "124" }, { accepted_identity: null }]],
  ]) {
    for (const transmitted of faults) {
      const run = simulate(event, { stepOutputs, transmitted });
      assert.equal(run.results[wheel].result, "success");
      assert.equal(run.results[handoff]?.result, "failure", JSON.stringify(transmitted));
      assert.deepEqual(run.windows, admitted);
    }
  }
});

test("the receiving Linux job accepts complete fresh and verified-reuse identities", () => {
  for (const [event, stepOutputs] of [[pr, freshOutputs], [formal, freshOutputs],
    [recheck, { recheck: reuseOutputs }], [recheckPR, { recheck: reuseOutputs }]]) {
    const run = simulate(event, { stepOutputs });
    assert.equal(run.results[handoff]?.result, "success");
    assert.equal(run.results[wheel].result, "success");
    if (stepOutputs.recheck) {
      assert.deepEqual(run.calls[luna], {
        product_commit: previous, wheel_artifact_id: "42", wheel_run_id: "123", test_commit: sha });
      assert.ok(!run.calls[desktop]);
    } else if (event === formal) {
      assert.deepEqual(run.calls[desktop], { product_commit: sha, wheel_artifact_id: "42", verify_upgrade: "true" });
    }
  }
});

test("a lost or contradictory mode on receipt cannot select the other consumer", () => {
  for (const receivedMode of ["", "unknown", "fresh"]) {
    const run = simulate(recheckPR, { receivedMode, stepOutputs: { recheck: reuseOutputs } });
    assert.equal(run.results[wheel].result, "success");
    assert.equal(run.results[handoff]?.result, "failure");
    assert.deepEqual(run.windows, []);
  }
});
test("a successful wheel alone cannot admit consumers after a failed, skipped or cancelled handoff", () => {
  for (const result of ["failure", "skipped", "cancelled", ""]) {
    const run = simulate(recheck, { stepOutputs: { recheck: reuseOutputs }, results: { [handoff]: result } });
    assert.equal(run.results[wheel].result, "success");
    assert.deepEqual(run.windows, []);
  }
  const run = simulate(formal, { cancelAt: handoff });
  assert.deepEqual(run.windows, windows);
  assert.equal(run.results[handoff]?.result, "skipped");
});
test("a recheck binds the test SHA to the same-repository PR head, independently of the merge SHA", () => {
  const event = { ...recheckPR, sha: "ef".repeat(20) };
  const ok = simulate(event, { stepOutputs: { recheck: reuseOutputs } });
  assert.equal(ok.results[handoff]?.result, "success");
  assert.deepEqual(ok.windows, [luna]);
  const wrong = simulate(event, { stepOutputs: { recheck: { ...reuseOutputs, test_commit: event.sha } } });
  assert.equal(wrong.results[handoff]?.result, "failure");
  assert.deepEqual(wrong.windows, []);
});

test("reusable calls take all input IDs from the checked record, with no field-by-field fallback", () => {
  for (const event of [recheck, recheckPR]) {
    const run = simulate(event, { stepOutputs: { recheck: reuseOutputs }, transmittedTo: {
      [luna]: { wheel_run_id: null, test_commit: null, artifact_id: null, product_commit: null } } });
    assert.deepEqual(run.windows, [luna]);
    assert.deepEqual(run.calls[luna], {
      product_commit: previous, wheel_artifact_id: "42", wheel_run_id: "123", test_commit: sha });
    assert.ok(!run.calls[desktop]);
  }
  // Even if only the final call had no record, an empty string cannot produce valid call inputs.
  const missing = { needs: { [wheel]: { outputs: {} } } };
  for (const consumer of [luna, desktop]) assert.throws(() => value(jobs[consumer].with.product_commit, missing));
});
