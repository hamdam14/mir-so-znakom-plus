import test from "node:test";
import assert from "node:assert/strict";
import worker, { checkAndDispatchWorkflow, runScheduledTasks } from "../src/index.js";

function makeResp(status, body = {}) {
  return {
    status,
    ok: status >= 200 && status < 300,
    async json() {
      return body;
    },
  };
}

test("skips dispatch when pipeline run is already in_progress", async () => {
  const calls = [];
  const fakeFetch = async (url, opts) => {
    calls.push({ url, method: opts.method });
    return makeResp(200, {
      workflow_runs: [{ id: 101, status: "in_progress", created_at: "2026-12-21T16:00:00Z" }],
    });
  };

  const res = await checkAndDispatchWorkflow({
    fetchFn: fakeFetch,
    owner: "hamdam14",
    repo: "mir-so-znakom-plus",
    workflowFile: "pipeline.yml",
    token: "ghp_test_token",
    minGapMinutes: 10,
    nowMs: Date.parse("2026-12-21T16:05:00Z"),
  });

  assert.equal(res.action, "skipped");
  assert.match(res.reason, /already_active/);
  assert.equal(calls.length, 1);
});

test("skips dispatch when GitHub Actions native schedule ran < 10 minutes ago", async () => {
  const calls = [];
  const fakeFetch = async (url, opts) => {
    calls.push({ url, method: opts.method });
    return makeResp(200, {
      workflow_runs: [{ id: 102, status: "completed", created_at: "2026-12-21T16:00:00Z" }],
    });
  };

  const res = await checkAndDispatchWorkflow({
    fetchFn: fakeFetch,
    owner: "hamdam14",
    repo: "mir-so-znakom-plus",
    workflowFile: "pipeline.yml",
    token: "ghp_test_token",
    minGapMinutes: 10,
    nowMs: Date.parse("2026-12-21T16:06:00Z"),
  });

  assert.equal(res.action, "skipped");
  assert.match(res.reason, /recent_run/);
  assert.equal(calls.length, 1);
});

test("dispatches pipeline.yml when idle and >= 10 minutes elapsed, with retry on transient 502", async () => {
  let postAttempts = 0;
  const fakeFetch = async (url, opts) => {
    if (opts.method === "GET") {
      return makeResp(200, {
        workflow_runs: [{ id: 103, status: "completed", created_at: "2026-12-21T15:40:00Z" }],
      });
    }
    postAttempts += 1;
    if (postAttempts === 1) {
      return makeResp(502, { message: "Bad Gateway" });
    }
    assert.equal(opts.body, JSON.stringify({ ref: "main" }));
    return makeResp(204);
  };

  const res = await checkAndDispatchWorkflow({
    fetchFn: fakeFetch,
    owner: "hamdam14",
    repo: "mir-so-znakom-plus",
    workflowFile: "pipeline.yml",
    token: "ghp_test_token",
    minGapMinutes: 10,
    nowMs: Date.parse("2026-12-21T16:00:00Z"),
  });

  assert.equal(res.action, "dispatched");
  assert.equal(res.status, 204);
  assert.equal(postAttempts, 2);
});

test("runScheduledTasks also checks healthcheck backup at 06:15 UTC", async () => {
  const dispatched = [];
  const fakeFetch = async (url, opts) => {
    if (opts.method === "GET") {
      return makeResp(200, { workflow_runs: [] });
    }
    dispatched.push(url);
    return makeResp(204);
  };

  const res = await runScheduledTasks(
    { GITHUB_OWNER: "hamdam14", GITHUB_REPO: "mir-so-znakom-plus", GH_DISPATCH_PAT: "tok" },
    new Date("2026-12-22T06:15:00Z"),
    fakeFetch
  );

  assert.equal(res.length, 2);
  assert.equal(dispatched.length, 2);
  assert.ok(dispatched.some((u) => u.includes("pipeline.yml/dispatches")));
  assert.ok(dispatched.some((u) => u.includes("healthcheck.yml/dispatches")));
});

test("GET /health never exposes secret and blocks non-health paths", async () => {
  const okResp = await worker.fetch(new Request("https://cron.example/health"), {
    GITHUB_OWNER: "hamdam14",
    GITHUB_REPO: "mir-so-znakom-plus",
    GH_DISPATCH_PAT: "super_secret_pat",
  });
  assert.equal(okResp.status, 200);
  const text = await okResp.text();
  assert.ok(!text.includes("super_secret_pat"));

  const blocked = await worker.fetch(new Request("https://cron.example/trigger", { method: "POST" }), {});
  assert.equal(blocked.status, 404);
});
