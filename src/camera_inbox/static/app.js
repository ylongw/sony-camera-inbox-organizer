const stateLabels = {
  starting: "启动中", idle: "空闲", scanning: "扫描中", processing: "处理中",
  paused: "已暂停", error: "错误", stopped: "已停止"
};

const failureKindLabels = {
  incomplete_transfer: "FTP 传输截断",
  metadata_error: "元数据异常",
  transcode_error: "转码失败",
  validation_error: "实况校验失败",
  io_error: "文件读写错误",
  disk_full: "磁盘空间不足",
  interrupted: "中断未完成",
};

let currentFilter = "all";

async function request(url, options = {}) {
  const response = await fetch(url, options);
  if (!response.ok) {
    const payload = await response.json().catch(() => ({}));
    throw new Error(payload.error || `HTTP ${response.status}`);
  }
  return response.json();
}

function escapeHtml(value) {
  const node = document.createElement("span");
  node.textContent = value == null ? "" : String(value);
  return node.innerHTML;
}

function fmtSize(bytes) {
  if (!bytes || bytes <= 0) return "-";
  if (bytes >= 1024 ** 3) return `${(bytes / 1024 ** 3).toFixed(2)} GiB`;
  if (bytes >= 1024 ** 2) return `${(bytes / 1024 ** 2).toFixed(1)} MiB`;
  return `${(bytes / 1024).toFixed(0)} KiB`;
}

function fmtElapsed(sec) {
  if (sec == null) return "-";
  if (sec < 1.0) return `${(sec * 1000).toFixed(0)}ms`;
  return `${sec.toFixed(2)}s`;
}

function renderStuckPanel(files) {
  const panel = document.querySelector("#stuck-panel");
  const list = document.querySelector("#stuck-list");
  const count = document.querySelector("#stuck-count");
  if (!panel || !list) return;
  count.textContent = files.length;
  panel.classList.toggle("hidden", files.length === 0);
  if (!files.length) {
    list.innerHTML = "";
    return;
  }
  list.innerHTML = files.map((item) => {
    const kindLabel = failureKindLabels[item.failure_kind] || item.failure_kind || "失败";
    return `<div class="stuck-item">
      <div class="stuck-meta">
        <div class="stuck-name">
          <span>${escapeHtml(item.filename)}</span>
          <span class="badge badge-kind">${escapeHtml(kindLabel)}</span>
          <span class="metric-sub">${fmtSize(item.size_bytes)}</span>
        </div>
        <div class="stuck-reason">${escapeHtml(item.error)}</div>
      </div>
      <div class="stuck-actions">
        <button class="button small retry-job" data-job-id="${item.job_id}" type="button">重试</button>
        <button class="button small danger-outline quarantine-job" data-job-id="${item.job_id}" data-filename="${escapeHtml(item.filename)}" type="button">移入隔离区</button>
      </div>
    </div>`;
  }).join("");
}

function renderWaitingPanel(files) {
  const panel = document.querySelector("#waiting-panel");
  const list = document.querySelector("#waiting-list");
  const count = document.querySelector("#waiting-count");
  if (!panel || !list) return;
  count.textContent = files.length;
  panel.classList.toggle("hidden", files.length === 0);
  if (!files.length) {
    list.innerHTML = "";
    return;
  }
  list.innerHTML = files.map((item) => `<div class="stuck-item">
    <div class="stuck-meta">
      <div class="stuck-name">
        <span>${escapeHtml(item.filename)}</span>
        <span class="metric-sub">${fmtSize(item.size_bytes)} · 已等待 ${item.age_seconds}s</span>
      </div>
      <div class="stuck-reason">${escapeHtml(item.reason)}</div>
    </div>
  </div>`).join("");
}

async function refreshStatus() {
  const state = document.querySelector("#worker-state");
  if (!state) return;
  try {
    const data = await request("/api/status");
    state.textContent = stateLabels[data.state] || data.state;
    state.className = `state state-${data.state}`;
    const watchMode = document.querySelector("#watch-mode");
    if (watchMode) {
      watchMode.textContent = data.automatic_enabled
        ? (data.inotify_active ? "inotify + 轮询" : "自动轮询")
        : "自动扫描已关闭";
    }
    const hw = data.hwaccel || {};
    const hwEl = document.querySelector("#hwaccel-state");
    const hwDetail = document.querySelector("#hwaccel-detail");
    if (hwEl) hwEl.textContent = hw.active === "vaapi" ? "VAAPI 核显" : "CPU 软编";
    if (hwDetail) {
      hwDetail.textContent = hw.driver || hw.detail || "";
      hwDetail.title = hw.driver || hw.detail || "";
    }

    const stuckCount = data.inbox_stuck_count || 0;
    const waitCount = data.inbox_waiting_count || 0;
    const healthEl = document.querySelector("#inbox-health");
    if (healthEl) {
      if (stuckCount > 0) {
        healthEl.textContent = `滞留 ${stuckCount} 项`;
        healthEl.className = "state-error";
      } else if (waitCount > 0) {
        healthEl.textContent = `传输等待 ${waitCount} 项`;
        healthEl.className = "state-processing";
      } else {
        healthEl.textContent = "清空正常";
        healthEl.className = "state-idle";
      }
    }
    const diskEl = document.querySelector("#disk-free");
    if (diskEl) {
      diskEl.textContent = data.disk_free_gb != null
        ? `剩余 ${Number(data.disk_free_gb).toFixed(1)} GiB${data.disk_low ? " (偏低)" : ""}`
        : "-";
    }

    const current = document.querySelector("#current-file");
    if (current) {
      current.textContent = data.current_file || "空闲";
      current.title = data.current_file || "";
    }
    const perf = document.querySelector("#perf-summary");
    if (perf && data.metrics) {
      const regMs = data.metrics.regular_recent20_avg_seconds != null
        ? `${Math.round(data.metrics.regular_recent20_avg_seconds * 1000)}ms` : "-";
      perf.textContent = `常规近20均值 ${regMs} · 累计 ${data.metrics.total_jobs}`;
    }

    renderStuckPanel(data.inbox_stuck_files || []);
    renderWaitingPanel(data.inbox_waiting_files || []);

    const error = document.querySelector("#runtime-error");
    const pathMsg = (data.path_errors || []).join("; ");
    const message = pathMsg || (stuckCount === 0 ? data.last_error : "");
    error.textContent = message || "";
    error.classList.toggle("hidden", !message);
  } catch (error) {
    state.textContent = "连接失败";
    state.className = "state state-error";
  }
}

async function refreshJobs() {
  const body = document.querySelector("#jobs-body");
  if (!body) return;
  const params = new URLSearchParams({ limit: "60" });
  if (currentFilter === "live") {
    params.set("live_only", "true");
  } else if (currentFilter !== "all") {
    params.set("status", currentFilter);
  }
  const { jobs } = await request(`/api/jobs?${params.toString()}`);
  if (!jobs.length) {
    body.innerHTML = '<tr><td class="empty" colspan="7">暂无匹配任务</td></tr>';
    return;
  }
  body.innerHTML = jobs.map((job) => {
    const elapsed = fmtElapsed(job.elapsed_seconds);
    const timingsTitle = job.stage_timings && Object.keys(job.stage_timings).length
      ? Object.entries(job.stage_timings).map(([k, v]) => `${k}: ${v}ms`).join(" | ")
      : "";
    const retry = job.status === "failed"
      ? `<button class="icon-button retry-job" data-job-id="${job.id}" title="精准重试该任务" aria-label="重试">↻</button>` : "";
    const detail = job.error || job.message;
    return `<tr>
      <td><span class="badge badge-${escapeHtml(job.status)}">${escapeHtml(job.status)}</span></td>
      <td class="file-cell" title="${escapeHtml(job.source_path)}">${escapeHtml(job.source_path)}</td>
      <td>${fmtSize(job.file_size)}</td>
      <td>${job.marks}</td>
      <td title="${escapeHtml(timingsTitle)}">${elapsed}</td>
      <td>${escapeHtml(job.finished_at || job.started_at || "-")}</td>
      <td>${retry}</td>
    </tr>${detail ? `<tr class="detail-row"><td></td><td colspan="6">${escapeHtml(detail)}</td></tr>` : ""}`;
  }).join("");
}

document.addEventListener("click", async (event) => {
  const scan = event.target.closest("#scan-now");
  if (scan) {
    scan.disabled = true;
    try { await request("/api/scan", { method: "POST" }); await refreshStatus(); }
    finally { window.setTimeout(() => { scan.disabled = false; }, 1000); }
  }
  const retryAll = event.target.closest("#retry-all-failed");
  if (retryAll) {
    retryAll.disabled = true;
    try { await request("/api/jobs/retry-failed", { method: "POST" }); await refreshStatus(); }
    finally { window.setTimeout(() => { retryAll.disabled = false; }, 1200); }
  }
  const refresh = event.target.closest("#refresh-jobs");
  if (refresh) await refreshJobs();

  const pill = event.target.closest(".pill");
  if (pill) {
    document.querySelectorAll(".pill").forEach((node) => node.classList.remove("active"));
    pill.classList.add("active");
    currentFilter = pill.dataset.filter || "all";
    await refreshJobs();
  }

  const retry = event.target.closest(".retry-job");
  if (retry) {
    retry.disabled = true;
    try {
      await request(`/api/jobs/${retry.dataset.jobId}/retry`, { method: "POST" });
      await refreshStatus();
      window.setTimeout(refreshJobs, 800);
    } finally {
      window.setTimeout(() => { retry.disabled = false; }, 1000);
    }
  }

  const quarantine = event.target.closest(".quarantine-job");
  if (quarantine) {
    const name = quarantine.dataset.filename || quarantine.dataset.jobId;
    if (!window.confirm(`确定把残缺/异常文件 ${name} 移出收件箱放入隔离区吗？（不会直接删除原文件）`)) {
      return;
    }
    quarantine.disabled = true;
    try {
      await request(`/api/inbox/quarantine/${quarantine.dataset.jobId}`, { method: "POST" });
      await refreshStatus();
      await refreshJobs();
    } catch (err) {
      window.alert(`移入隔离区失败: ${err.message}`);
      quarantine.disabled = false;
    }
  }
});

if (document.querySelector("#worker-state")) {
  refreshStatus();
  refreshJobs();
  window.setInterval(refreshStatus, 2500);
  window.setInterval(refreshJobs, 10000);
}
