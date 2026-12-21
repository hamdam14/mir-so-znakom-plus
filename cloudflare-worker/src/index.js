/**
 * Облачный резервный планировщик (0 €/мес) для «Мир со знаком плюс».
 *
 * Работает на Cloudflare Workers Free (1 Cron Trigger: каждые 15 минут UTC).
 * - Сохраняет основное расписание GitHub Actions: если GitHub Actions сам недавно
 *   запустил workflow (< MIN_GAP_MINUTES назад) или запуск уже queued/in_progress —
 *   пропускает триггер, полностью исключая гонки и двойные публикации.
 * - Запускает `pipeline.yml` каждые 15 минут, а также страхует `healthcheck.yml`,
 *   `analytics.yml` и `token_refresh.yml`, если встроенный cron GitHub их пропустил.
 * - Токен `GH_DISPATCH_PAT` хранится исключительно в зашифрованных Worker Secrets.
 */

const GITHUB_API_BASE = "https://api.github.com";

export function buildGitHubHeaders(token) {
  return {
    Authorization: `Bearer ${token}`,
    Accept: "application/vnd.github+json",
    "X-GitHub-Api-Version": "2022-11-28",
    "User-Agent": "mir-so-znakom-plus-cloudflare-cron/1.0",
    "Content-Type": "application/json",
  };
}

export async function fetchWithRetry(fetchFn, url, options, maxAttempts = 3, baseDelayMs = 600) {
  let lastError = null;
  for (let attempt = 1; attempt <= maxAttempts; attempt++) {
    try {
      const resp = await fetchFn(url, options);
      if (resp.status >= 500 || resp.status === 429) {
        if (attempt < maxAttempts) {
          await new Promise((r) => setTimeout(r, baseDelayMs * Math.pow(2, attempt - 1)));
          continue;
        }
      }
      return resp;
    } catch (err) {
      lastError = err;
      if (attempt < maxAttempts) {
        await new Promise((r) => setTimeout(r, baseDelayMs * Math.pow(2, attempt - 1)));
        continue;
      }
    }
  }
  throw lastError || new Error("Network failure contacting GitHub API");
}

/**
 * Проверяет последние запуски workflow и запускает workflow_dispatch,
 * только если нет активного запуска и прошло >= minGapMinutes с последнего старта.
 */
export async function checkAndDispatchWorkflow({
  fetchFn = fetch,
  owner,
  repo,
  ref = "main",
  workflowFile,
  token,
  minGapMinutes = 10,
  nowMs = Date.now(),
}) {
  if (!token) {
    return { workflow: workflowFile, action: "error", reason: "missing_GH_DISPATCH_PAT" };
  }

  const headers = buildGitHubHeaders(token);
  const runsUrl = `${GITHUB_API_BASE}/repos/${owner}/${repo}/actions/workflows/${encodeURIComponent(workflowFile)}/runs?per_page=3`;
  const runsResp = await fetchWithRetry(fetchFn, runsUrl, { method: "GET", headers });

  if (!runsResp.ok) {
    return {
      workflow: workflowFile,
      action: "error",
      reason: `list_runs_http_${runsResp.status}`,
    };
  }

  const runsData = await runsResp.json();
  const runs = Array.isArray(runsData?.workflow_runs) ? runsData.workflow_runs : [];

  // 1. Защита от одновременных запусков
  const activeRun = runs.find(
    (r) => r.status === "queued" || r.status === "in_progress" || r.status === "waiting"
  );
  if (activeRun) {
    return {
      workflow: workflowFile,
      action: "skipped",
      reason: `already_active(${activeRun.status}:${activeRun.id})`,
    };
  }

  // 2. Защита от наложения с основным cron GitHub Actions или недавним ручным запуском
  if (runs.length > 0 && runs[0]?.created_at) {
    const lastCreatedMs = Date.parse(runs[0].created_at);
    if (!Number.isNaN(lastCreatedMs)) {
      const elapsedMin = (nowMs - lastCreatedMs) / 60000;
      if (elapsedMin < minGapMinutes) {
        return {
          workflow: workflowFile,
          action: "skipped",
          reason: `recent_run(${elapsedMin.toFixed(1)}m<${minGapMinutes}m)`,
        };
      }
    }
  }

  // 3. Запуск workflow_dispatch (на стороне GitHub Actions дополнительно действует concurrency: mir-media-state)
  const dispatchUrl = `${GITHUB_API_BASE}/repos/${owner}/${repo}/actions/workflows/${encodeURIComponent(workflowFile)}/dispatches`;
  const dispatchResp = await fetchWithRetry(fetchFn, dispatchUrl, {
    method: "POST",
    headers,
    body: JSON.stringify({ ref }),
  });

  if (dispatchResp.status === 204 || dispatchResp.ok) {
    return { workflow: workflowFile, action: "dispatched", status: dispatchResp.status };
  }

  return {
    workflow: workflowFile,
    action: "error",
    reason: `dispatch_http_${dispatchResp.status}`,
  };
}

/**
 * Единый 15-минутный планировщик:
 * - всегда проверяет/запускает pipeline.yml (minGap = 10 мин)
 * - в резервные UTC-окна проверяет, не пропустил ли GitHub cron для healthcheck, analytics и token_refresh
 */
export async function runScheduledTasks(env, now = new Date(), fetchFn = fetch) {
  const owner = (env.GITHUB_OWNER || "hamdam14").trim();
  const repo = (env.GITHUB_REPO || "mir-so-znakom-plus").trim();
  const ref = (env.GITHUB_REF || "main").trim();
  const token = (env.GH_DISPATCH_PAT || "").trim();
  const minGap = Math.max(5, Number(env.MIN_GAP_MINUTES || 10));
  const nowMs = now.getTime();

  const results = [];

  // 1. Основной 15-минутный цикл публикаций и сбора новостей
  results.push(
    await checkAndDispatchWorkflow({
      fetchFn,
      owner,
      repo,
      ref,
      workflowFile: "pipeline.yml",
      token,
      minGapMinutes: minGap,
      nowMs,
    })
  );

  const utcHour = now.getUTCHours();
  const utcMin = now.getUTCMinutes();
  const utcDay = now.getUTCDate();

  // 2. Резерв для ежедневной самодиагностики (06:15 UTC, если GitHub cron в 06:09 не сработал)
  if (utcHour === 6 && utcMin >= 15 && utcMin < 30) {
    results.push(
      await checkAndDispatchWorkflow({
        fetchFn,
        owner,
        repo,
        ref,
        workflowFile: "healthcheck.yml",
        token,
        minGapMinutes: 20 * 60,
        nowMs,
      })
    );
  }

  // 3. Резерв для ежедневных метрик/аналитики (20:15 UTC, если GitHub cron в 20:08 не сработал)
  if (utcHour === 20 && utcMin >= 15 && utcMin < 30) {
    results.push(
      await checkAndDispatchWorkflow({
        fetchFn,
        owner,
        repo,
        ref,
        workflowFile: "analytics.yml",
        token,
        minGapMinutes: 20 * 60,
        nowMs,
      })
    );
  }

  // 4. Резерв для понедельничного еженедельного отчёта (понедельник 05:15 UTC)
  if (now.getUTCDay() === 1 && utcHour === 5 && utcMin >= 15 && utcMin < 30) {
    results.push(
      await checkAndDispatchWorkflow({
        fetchFn,
        owner,
        repo,
        ref,
        workflowFile: "analytics.yml",
        token,
        minGapMinutes: 6 * 60,
        nowMs,
      })
    );
  }

  // 5. Резерв для автопродления 60-дневного токена Threads (1-го и 21-го числа в 04:15 UTC)
  if ((utcDay === 1 || utcDay === 21) && utcHour === 4 && utcMin >= 15 && utcMin < 30) {
    results.push(
      await checkAndDispatchWorkflow({
        fetchFn,
        owner,
        repo,
        ref,
        workflowFile: "token_refresh.yml",
        token,
        minGapMinutes: 10 * 24 * 60,
        nowMs,
      })
    );
  }

  return results;
}

export default {
  async scheduled(controller, env, ctx) {
    const now = new Date(controller.scheduledTime || Date.now());
    const results = await runScheduledTasks(env, now);
    console.log(JSON.stringify({ event: "cron_tick", scheduledAt: now.toISOString(), results }));
  },

  async fetch(request, env) {
    const url = new URL(request.url);
    if (request.method === "GET" && url.pathname === "/health") {
      return new Response(
        JSON.stringify({
          ok: true,
          service: "mir-so-znakom-plus-cron",
          repo: `${env.GITHUB_OWNER || "hamdam14"}/${env.GITHUB_REPO || "mir-so-znakom-plus"}`,
          token_configured: Boolean(env.GH_DISPATCH_PAT),
        }),
        { status: 200, headers: { "Content-Type": "application/json" } }
      );
    }
    return new Response("Not Found", { status: 404 });
  },
};
