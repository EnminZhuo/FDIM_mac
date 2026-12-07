<script setup>
import { computed, onMounted, ref } from "vue";

const activeTab = ref("workbench");
const seedCases = ref([]);
const selectedKey = ref("");
const actorId = ref("DOC-THX-001");
const authToken = ref("local-workstation-demo-token");

const running = ref(false);
const errorBanner = ref("");
const currentRunId = ref("");
const runStatus = ref("");
const sseEvents = ref([]);
const categoryStatuses = ref({});
const hisSources = ref([]);
const draft = ref(null);
const editableSummary = ref("");
const reviewNote = ref("");
const highlightedRefId = ref("");

// /records audit view state
const recordsList = ref([]);
const selectedRecordDetail = ref(null);
const loadingRecords = ref(false);

const categoryLabels = {
  patient_demographics: "1. 患者基本资料",
  encounter_info: "2. 当前住院信息",
  structured_clinical_data: "3. 结构化临床数据",
  clinical_documents: "4. 当前住院病历文书",
  latest_outpatient_record: "5. 入院前最近一次门诊",
};

const selectedCase = computed(() =>
  seedCases.value.find((c) => `${c.patient_id}|${c.encounter_id}` === selectedKey.value),
);

function buildHeaders() {
  return {
    Authorization: `Bearer ${authToken.value}`,
    "Content-Type": "application/json",
    "X-Actor-Id": actorId.value,
    "X-Department-Code": "THORACIC_SURGERY",
    "X-Request-Id": `ui-${Date.now()}`,
  };
}

async function loadSeedCases() {
  errorBanner.value = "";
  try {
    const resp = await fetch("/api/v1/seed-cases", { headers: buildHeaders() });
    const body = await resp.json();
    if (!resp.ok) {
      throw new Error(body.message || `HTTP ${resp.status}`);
    }
    seedCases.value = body.data?.items || [];
    if (seedCases.value.length > 0 && !selectedKey.value) {
      const first = seedCases.value[0];
      selectedKey.value = `${first.patient_id}|${first.encounter_id}`;
    }
  } catch (err) {
    errorBanner.value = `加载种子病例失败：${err.message}`;
  }
}

async function startDiagnosticRun() {
  if (!selectedCase.value) return;
  running.value = true;
  errorBanner.value = "";
  sseEvents.value = [];
  categoryStatuses.value = {};
  hisSources.value = [];
  draft.value = null;
  editableSummary.value = "";
  reviewNote.value = "";
  highlightedRefId.value = "";
  runStatus.value = "queued";

  try {
    const submitResp = await fetch("/api/v1/diagnostic-runs", {
      method: "POST",
      headers: buildHeaders(),
      body: JSON.stringify({
        patient_id: selectedCase.value.patient_id,
        encounter_id: selectedCase.value.encounter_id,
        department: "thoracic_surgery",
      }),
    });
    const submitBody = await submitResp.json();
    if (submitResp.status !== 202) {
      throw new Error(submitBody.message || `受理失败 HTTP ${submitResp.status}`);
    }
    const runId = submitBody.data.run_id;
    currentRunId.value = runId;

    // Stream SSE via fetch() so Authorization headers stay out of URL query strings
    await consumeSSE(runId);

    // Fetch validated draft & full audit snapshot after terminal event
    await fetchRunAndSources(runId);
    await loadRecordsList();
  } catch (err) {
    errorBanner.value = `分析执行异常：${err.message}`;
  } finally {
    running.value = false;
  }
}

async function consumeSSE(runId) {
  const resp = await fetch(`/api/v1/diagnostic-runs/${runId}/events`, {
    headers: buildHeaders(),
  });
  if (!resp.ok || !resp.body) {
    throw new Error(`SSE 连接失败 HTTP ${resp.status}`);
  }
  const reader = resp.body.getReader();
  const decoder = new TextDecoder("utf-8");
  let buffer = "";

  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    buffer += decoder.decode(value, { stream: true });
    const frames = buffer.split("\n\n");
    buffer = frames.pop() || "";

    for (const frame of frames) {
      let eventName = "";
      let dataLine = "";
      for (const line of frame.split("\n")) {
        if (line.startsWith("event: ")) eventName = line.slice(7).trim();
        else if (line.startsWith("data: ")) dataLine = line.slice(6).trim();
      }
      if (eventName && dataLine) {
        const parsed = JSON.parse(dataLine);
        sseEvents.value.push({ event_type: eventName, ...parsed });
        if (eventName === "his_fetched" && parsed.payload?.category_statuses) {
          categoryStatuses.value = parsed.payload.category_statuses;
        }
      }
    }
  }
}

async function fetchRunAndSources(runId) {
  const [detailResp, recordResp] = await Promise.all([
    fetch(`/api/v1/diagnostic-runs/${runId}`, { headers: buildHeaders() }),
    fetch(`/api/v1/records/${runId}`, { headers: buildHeaders() }),
  ]);
  const detailBody = await detailResp.json();
  const recordBody = await recordResp.json();

  if (detailResp.ok && detailBody.data) {
    runStatus.value = detailBody.data.status;
    categoryStatuses.value = detailBody.data.category_statuses || {};
    draft.value = detailBody.data.draft;
    editableSummary.value = detailBody.data.draft?.summary || "";
    if (detailBody.data.error_code) {
      errorBanner.value = `任务阻断 [${detailBody.data.error_code}]：${detailBody.data.error_message || ""}`;
    }
  }
  if (recordResp.ok && recordBody.data?.run?.his_snapshot?.sources) {
    hisSources.value = recordBody.data.run.his_snapshot.sources;
  }
}

function highlightSource(refId) {
  highlightedRefId.value = refId;
  const el = document.getElementById(`src-${refId}`);
  if (el) {
    el.scrollIntoView({ behavior: "smooth", block: "center" });
  }
}

async function loadRecordsList() {
  loadingRecords.value = true;
  try {
    const resp = await fetch("/api/v1/records?limit=30", { headers: buildHeaders() });
    const body = await resp.json();
    if (resp.ok && body.data) {
      recordsList.value = body.data.items || [];
    }
  } finally {
    loadingRecords.value = false;
  }
}

async function inspectRecord(runId) {
  const resp = await fetch(`/api/v1/records/${runId}`, { headers: buildHeaders() });
  const body = await resp.json();
  if (resp.ok && body.data) {
    selectedRecordDetail.value = body.data;
  }
}

function openRecordsTab() {
  activeTab.value = "records";
  loadRecordsList();
}

onMounted(async () => {
  await loadSeedCases();
  await loadRecordsList();
});
</script>

<template>
  <div class="app-shell">
    <header class="topbar">
      <div class="brand">
        <h1>FDIM FM-01 胸外科临床诊断辅助工作台（Vue 3 联调测试）</h1>
        <p>PER 主控编排 · M6 Agentic RAG · Harness 120K 隔离 · 4 表只读留痕</p>
      </div>
      <nav class="tabs">
        <button
          class="tab-btn"
          :class="{ active: activeTab === 'workbench' }"
          @click="activeTab = 'workbench'"
        >
          诊断辅助对照台
        </button>
        <button
          class="tab-btn"
          :class="{ active: activeTab === 'records' }"
          @click="openRecordsTab"
        >
          只读留痕排错 (/records)
        </button>
      </nav>
    </header>

    <div class="safety-banner">
      <strong>临床安全边界提示：</strong>
      本系统输出的七栏草稿严格定位为<strong>临床辅助参考</strong>，供授权医生对照原始资料本地编辑复核，<strong>绝不提供自动写回 HIS 正式诊断或医嘱的能力</strong>；草稿须经 Schema 与
      <code>allowed_refs</code> 硬校验落库后方可显示。
    </div>

    <div v-if="errorBanner" class="error-box" style="margin-bottom: 14px">
      {{ errorBanner }}
    </div>

    <!-- TAB 1: WORKBENCH -->
    <template v-if="activeTab === 'workbench'">
      <section class="card">
        <h2>1. 选择授权患者与住院批次（单次静态快照分析）</h2>
        <div class="controls-row">
          <select v-model="selectedKey" :disabled="running">
            <option
              v-for="item in seedCases"
              :key="item.case_id"
              :value="`${item.patient_id}|${item.encounter_id}`"
            >
              {{ item.case_id }} | {{ item.patient_id }} / {{ item.encounter_id }} —
              {{ item.description }}
            </option>
          </select>
          <input v-model="actorId" placeholder="医生工号 X-Actor-Id" style="width: 150px" />
          <button
            class="primary-btn"
            :disabled="running || !selectedCase"
            @click="startDiagnosticRun"
          >
            {{ running ? "分析执行中..." : "发起诊断辅助分析 (POST 202)" }}
          </button>
          <button
            v-if="currentRunId"
            class="secondary-btn"
            @click="
              activeTab = 'records';
              inspectRecord(currentRunId);
            "
          >
            查看本次 4 表留痕
          </button>
        </div>
      </section>

      <section v-if="sseEvents.length > 0" class="card">
        <h2>
          2. SSE 实时阶段进度（Run: <span class="mono">{{ currentRunId }}</span> · 状态:
          {{ runStatus }}）
        </h2>
        <div class="timeline">
          <span
            v-for="(ev, idx) in sseEvents"
            :key="idx"
            class="event-chip"
            :class="ev.event_type"
          >
            {{ idx + 1 }}. {{ ev.event_type }}
            <template v-if="ev.payload?.task_id"> ({{ ev.payload.task_id }})</template>
            <template v-if="ev.payload?.decision"> [{{ ev.payload.decision }}]</template>
          </span>
        </div>
      </section>

      <div v-if="currentRunId" class="split-grid">
        <!-- LEFT: 5-category HIS statuses & raw sources -->
        <section class="card">
          <h2>3. 授权五类 HIS 资料状态与原始记录对照</h2>
          <div class="status-pills">
            <span
              v-for="(label, key) in categoryLabels"
              :key="key"
              class="pill"
              :class="categoryStatuses[key] || 'absent'"
            >
              {{ label }}：{{ categoryStatuses[key] || "pending" }}
            </span>
          </div>
          <p v-if="hisSources.length === 0" style="color: var(--muted); font-size: 13px">
            暂无可展示的原始记录快照。
          </p>
          <div
            v-for="src in hisSources"
            :id="`src-${src.source_id}`"
            :key="src.source_id"
            class="source-item"
            :class="{ highlighted: highlightedRefId === src.source_id }"
          >
            <div class="source-meta">
              <strong>{{ src.title }}</strong>
              <span class="mono">{{ src.source_id }}</span>
            </div>
            <div style="font-size: 13px">{{ src.raw_text }}</div>
          </div>
        </section>

        <!-- RIGHT: Validated 7-section draft -->
        <section class="card">
          <h2>4. 七栏诊断辅助草稿（已过 Schema + allowed_refs 落库门禁）</h2>
          <p v-if="!draft" style="color: var(--muted); font-size: 13px">
            未通过发布门禁前草稿恒为 <code>null</code>（绝不流式直出未校验草稿）。
          </p>
          <template v-else>
            <div class="draft-section">
              <h3>① 病情摘要（summary · 支持医生本地编辑复核）</h3>
              <textarea v-model="editableSummary" class="draft-textarea" />
            </div>

            <div class="draft-section">
              <h3>② 主要问题（main_problems）</h3>
              <div v-for="p in draft.main_problems" :key="p.problem_id" style="margin-bottom: 6px">
                <strong>{{ p.problem_id }} {{ p.title }}</strong>：{{ p.status_summary }}
                <div>
                  <span
                    v-for="ref in p.ref_ids"
                    :key="ref"
                    class="ref-tag"
                    @click="highlightSource(ref)"
                  >
                    {{ ref }}
                  </span>
                </div>
              </div>
            </div>

            <div class="draft-section">
              <h3>③ 诊断参考（diagnostic_references）</h3>
              <div
                v-for="(d, idx) in draft.diagnostic_references"
                :key="idx"
                style="margin-bottom: 6px"
              >
                <strong>{{ d.diagnosis_name }}</strong> [{{ d.likelihood }}] — {{ d.rationale }}
                <div>
                  <span
                    v-for="ref in d.ref_ids"
                    :key="ref"
                    class="ref-tag"
                    @click="highlightSource(ref)"
                  >
                    {{ ref }}
                  </span>
                </div>
              </div>
            </div>

            <div class="draft-section">
              <h3>④ 支持依据（supporting_evidence）</h3>
              <div
                v-for="(ev, idx) in draft.supporting_evidence"
                :key="idx"
                style="margin-bottom: 6px"
              >
                • {{ ev.claim }}
                <div>
                  <span
                    v-for="ref in ev.ref_ids"
                    :key="ref"
                    class="ref-tag"
                    @click="highlightSource(ref)"
                  >
                    {{ ref }}
                  </span>
                </div>
              </div>
            </div>

            <div class="draft-section">
              <h3>⑤ 矛盾依据（contradicting_evidence）</h3>
              <p
                v-if="draft.contradicting_evidence.length === 0"
                style="color: var(--muted); font-size: 13px; margin: 0"
              >
                当前未识别出显式矛盾依据。
              </p>
              <div v-for="(ce, idx) in draft.contradicting_evidence" :key="idx">
                • {{ ce.claim }}
              </div>
            </div>

            <div class="draft-section">
              <h3>⑥ 待补充信息（missing_information · 严分 absent 与 unknown）</h3>
              <div
                v-for="(m, idx) in draft.missing_information"
                :key="idx"
                style="margin-bottom: 6px; font-size: 13px"
              >
                <span class="missing-tag" :class="m.reason">{{ m.reason }}</span>
                <strong>{{ m.item }}</strong>：{{ m.details }}
              </div>
            </div>

            <div class="draft-section">
              <h3>⑦ 来源出处（sources · 全部来自 allowed_refs 白名单）</h3>
              <div
                v-for="s in draft.sources"
                :key="s.ref_id"
                style="margin-bottom: 6px; font-size: 12px"
              >
                <span class="ref-tag" @click="highlightSource(s.ref_id)">{{ s.ref_id }}</span>
                <span>[{{ s.source_type }}] {{ s.title }} — {{ s.excerpt }}</span>
              </div>
            </div>

            <div class="draft-section">
              <h3>医生本地复核批注（仅留存本地页面，绝不写回 HIS）</h3>
              <input
                v-model="reviewNote"
                placeholder="输入复核修改意见（不会触发任何 HIS 写回）..."
                style="width: 100%"
              />
            </div>
          </template>
        </section>
      </div>
    </template>

    <!-- TAB 2: /records READ-ONLY AUDIT TRACE -->
    <template v-else>
      <section class="card">
        <div style="display: flex; justify-content: space-between; align-items: center">
          <h2>只读留痕运行列表（GET /api/v1/records）</h2>
          <button class="secondary-btn" :disabled="loadingRecords" @click="loadRecordsList">
            刷新留痕列表
          </button>
        </div>
        <table>
          <thead>
            <tr>
              <th>run_id</th>
              <th>患者 / 住院批次</th>
              <th>状态</th>
              <th>错误码</th>
              <th>创建时间</th>
            </tr>
          </thead>
          <tbody>
            <tr
              v-for="row in recordsList"
              :key="row.run_id"
              class="clickable"
              @click="inspectRecord(row.run_id)"
            >
              <td class="mono">{{ row.run_id }}</td>
              <td>{{ row.patient_id }} / {{ row.encounter_id }}</td>
              <td>{{ row.status }}</td>
              <td class="mono">{{ row.error_code || "-" }}</td>
              <td class="mono">{{ row.created_at }}</td>
            </tr>
          </tbody>
        </table>
      </section>

      <section v-if="selectedRecordDetail" class="card">
        <h2>
          4 表步骤血缘与用量明细（<span class="mono">{{ selectedRecordDetail.run.run_id }}</span>）
        </h2>
        <h3>步骤轨迹（agent_steps：{{ selectedRecordDetail.steps.length }} 条）</h3>
        <table>
          <thead>
            <tr>
              <th>step_execution_id</th>
              <th>parent_step_id</th>
              <th>node / task</th>
              <th>rev</th>
              <th>状态</th>
              <th>skills_version_hash</th>
              <th>validation_results</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="st in selectedRecordDetail.steps" :key="st.step_execution_id">
              <td class="mono">{{ st.step_execution_id }}</td>
              <td class="mono">{{ st.parent_step_id || "-" }}</td>
              <td>{{ st.node_name }} / {{ st.task_id || "-" }}</td>
              <td>{{ st.plan_revision ?? "-" }}</td>
              <td>{{ st.status }}</td>
              <td class="mono">
                {{ st.skills_version_hash ? st.skills_version_hash.slice(0, 12) : "-" }}
              </td>
              <td class="mono">{{ JSON.stringify(st.validation_results) }}</td>
            </tr>
          </tbody>
        </table>

        <h3 style="margin-top: 16px">
          逐次模型调用用量（agent_usage：{{ selectedRecordDetail.usage.length }} 条 · 缺失 Token
          严守 null）
        </h3>
        <table>
          <thead>
            <tr>
              <th>usage_id</th>
              <th>attempt</th>
              <th>provider / model</th>
              <th>prompt / completion / total</th>
              <th>latency_ms</th>
              <th>status</th>
            </tr>
          </thead>
          <tbody>
            <tr v-for="u in selectedRecordDetail.usage" :key="u.usage_id">
              <td class="mono">{{ u.usage_id }}</td>
              <td>{{ u.attempt_no }}</td>
              <td>{{ u.provider }} / {{ u.model_name }}</td>
              <td class="mono">
                {{ u.prompt_tokens ?? "null" }} / {{ u.completion_tokens ?? "null" }} /
                {{ u.total_tokens ?? "null" }}
              </td>
              <td>{{ u.latency_ms }}</td>
              <td>{{ u.status }}</td>
            </tr>
          </tbody>
        </table>
      </section>
    </template>
  </div>
</template>
