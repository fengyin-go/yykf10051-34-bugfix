<template>
  <section class="page" :data-module="meta.key">
    <header class="page-head">
      <div>
        <h2>{{ meta.name }}</h2>
        <p class="page-desc">{{ meta.desc }}</p>
      </div>
      <div class="page-actions">
        <button class="btn primary" data-testid="open-create" type="button" @click="openCreate">
          登记{{ meta.entity }}
        </button>
        <button class="btn" data-testid="export" type="button" @click="exportRows">
          导出{{ meta.name }}清单
        </button>
      </div>
    </header>

    <div class="stat-row">
      <article v-for="item in stats" :key="item.label" class="stat-card">
        <span class="stat-label">{{ item.label }}</span>
        <strong class="stat-value">{{ item.value }}</strong>
      </article>
    </div>

    <p class="status-legend">
      <span v-for="item in statusSummary" :key="item.status" class="legend-item">
        {{ item.status }}：{{ item.count }}
      </span>
    </p>

    <form class="filter-bar" @submit.prevent="reload">
      <label v-for="field in filterFields" :key="field" class="filter-item">
        <span>{{ field }}</span>
        <input v-model="filters[field]" :data-testid="`filter-${field}`" :placeholder="`按${field}检索`" />
      </label>
      <button class="btn" data-testid="query" type="submit">查询</button>
      <button class="btn ghost" data-testid="reset" type="button" @click="resetFilters">重置条件</button>
    </form>

    <div class="table-scroll"><table class="data-table">
      <thead>
        <tr>
          <th v-for="column in meta.fields" :key="column">{{ column }}</th>
          <th>当前状态</th>
          <th>可执行动作</th>
        </tr>
      </thead>
      <tbody>
        <tr v-for="row in rows" :key="String(row.id)" :data-testid="`row-${row.id}`" :data-status="String(row.status)">
          <td v-for="column in meta.fields" :key="column" :title="cellTitle(row[column])">
            {{ formatCell(row[column]) }}
          </td>
          <td>{{ row.status }}</td>
          <td class="row-actions">
            <button
              v-for="action in meta.actions"
              :key="action"
              class="link"
              type="button"
              :data-testid="`action-${row.id}-${action}`"
              @click="runAction(action, row)"
            >
              {{ action }}
            </button>
          </td>
        </tr>
        <tr v-if="!rows.length">
          <td :colspan="meta.fields.length + 2" class="empty-state">
            暂无{{ meta.name }}数据，可先登记{{ meta.entity }}
          </td>
        </tr>
      </tbody>
    </table></div>

    <div v-if="showCreate" class="modal-backdrop" data-testid="create-modal">
      <form class="modal" @submit.prevent="submitCreate">
        <h3>登记{{ meta.entity }}</h3>
        <datalist v-if="meta.key === 'accept'" id="repair-plan-codes">
          <option v-for="plan in planOptions" :key="plan.code" :value="plan.code">
            {{ plan.status }} · {{ plan.scopesText }}
          </option>
        </datalist>
        <label v-for="field in meta.fields" :key="field" class="create-field">
          <span>{{ field }}</span>
          <textarea
            v-if="isJsonField(field)"
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            rows="5"
            placeholder='JSON 数组，例如 [{"事项类型":"方案撤回","模块":"repair","方案编号":"WX-480"}]'
          ></textarea>
          <input
            v-else
            v-model="createValues[field]"
            :data-testid="`create-${field}`"
            :list="meta.key === 'accept' && field === '养护方案' ? 'repair-plan-codes' : undefined"
            :required="requiredFields.includes(field)"
          />
        </label>

        <div v-if="meta.key === 'accept'" class="plan-check" data-testid="plan-check">
          <template v-if="selectedPlan">
            <p class="plan-check-title">已核对原方案「{{ selectedPlan.code }}」（当前状态：{{ selectedPlan.status }}）</p>
            <ul v-if="selectedPlan.scopeList.length">
              <li v-for="scope in selectedPlan.scopeList" :key="scope.name" :data-testid="`scope-${scope.name}`">
                {{ scope.name }}：施工 {{ scope.construction }} ／ 验收 {{ scope.acceptance }}
                <template v-if="scope.credentials.length">；凭据 {{ scope.credentials.join('、') }}</template>
              </li>
            </ul>
            <p v-else class="plan-check-empty">该方案尚未登记分段完工清单，验收将按整方案核对。</p>
          </template>
          <p v-else-if="planCodeInput" class="plan-check-warn" data-testid="plan-missing-warning">
            未在养护方案中查到编号「{{ planCodeInput }}」，提交后将被拒绝：完工验收必须关联真实方案。
          </p>
          <p v-else class="plan-check-hint">可从养护方案编号下拉中选择真实方案；系统会按完工清单核对交工范围与凭据。</p>
        </div>

        <p v-if="formError" class="form-error" data-testid="create-error">{{ formError }}</p>
        <div class="page-actions">
          <button class="btn" type="button" @click="showCreate = false">取消</button>
          <button class="btn primary" data-testid="submit-create" type="submit" :disabled="creating">
            {{ creating ? '提交中…' : '确认登记' }}
          </button>
        </div>
      </form>
    </div>

    <footer class="page-foot">
      <span>共 {{ total }} 条{{ meta.name }}记录</span>
      <span v-if="noticeMessage" class="success-text" data-testid="action-notice">{{ noticeMessage }}</span>
      <span v-if="errorMessage" class="error-text" data-testid="page-error">{{ errorMessage }}</span>
    </footer>
  </section>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'

import {
  createEntry,
  downloadEntries,
  listEntries,
  moduleMeta,
  runAction as applyAction,
} from '@/api/backend-service'
import type { EntryRow } from '@/data/types'

const props = defineProps<{ moduleKey: string }>()
const meta = moduleMeta(props.moduleKey)
const rows = ref<EntryRow[]>([])
const total = ref(0)
const errorMessage = ref('')
const noticeMessage = ref('')
const formError = ref('')
const filters = ref<Record<string, string>>({})
const filterFields = meta.fields.slice(0, 3)
const showCreate = ref(false)
const creating = ref(false)
const createValues = ref<Record<string, string>>({})
const requiredFields = meta.requiredFields ?? meta.fields.slice(0, 3)
type ScopeInfo = {
  name: string
  construction: string
  acceptance: string
  credentials: string[]
}
type PlanOption = { code: string; status: string; scopesText: string; scopeList: ScopeInfo[] }

const planOptions = ref<PlanOption[]>([])

const stats = computed(() => [
  { label: meta.metrics[0], value: total.value },
  { label: meta.metrics[1], value: countByMetric(meta.metrics[1]) },
  { label: meta.metrics[2], value: countByMetric(meta.metrics[2]) },
])
const statusSummary = computed(() =>
  meta.statuses.map((status) => ({
    status,
    count: rows.value.filter((row) => String(row.status) === status).length,
  })),
)

function countByMetric(metric: string): number {
  const matched = meta.statuses.find((status) => metric.includes(status))
  if (matched) return rows.value.filter((row) => String(row.status) === matched).length
  if (meta.statuses.includes('已确认')) {
    return rows.value.filter((row) => row.status === '已确认').length
  }
  return rows.value.filter((row) => String(row.status) === meta.statuses[meta.statuses.length - 1]).length
}

function isJsonField(field: string): boolean {
  return Boolean(meta.jsonFields?.includes(field))
}

function formatCell(value: unknown): string {
  if (value === null || value === undefined || value === '') return '—'
  if (typeof value === 'object') {
    const text = JSON.stringify(value)
    return text.length > 160 ? `${text.slice(0, 160)}…` : text
  }
  return String(value)
}

function cellTitle(value: unknown): string {
  return typeof value === 'object' && value !== null ? JSON.stringify(value) : ''
}

const planCodeInput = computed(() => (createValues.value['养护方案'] ?? '').trim())
const selectedPlan = computed(() =>
  planOptions.value.find((plan) => plan.code === planCodeInput.value) ?? null,
)

async function loadPlanOptions() {
  if (meta.key !== 'accept') return
  try {
    const payload = await listEntries('repair', {})
    planOptions.value = payload.items.map((plan) => {
      const checklist = Array.isArray(plan['完工清单']) ? (plan['完工清单'] as EntryRow[]) : []
      const scopeList: ScopeInfo[] = checklist.map((item) => ({
        name: String(item['范围'] ?? item['分段'] ?? '未命名分段'),
        construction: String(item['施工状态'] ?? '未填报'),
        acceptance: String(item['验收状态'] ?? '未验收'),
        credentials: Array.isArray(item['交工凭据'])
          ? (item['交工凭据'] as unknown[]).map((cred) =>
              typeof cred === 'string' ? cred : String((cred as Record<string, unknown>)['凭据编号'] ?? ''))
          : [],
      }))
      return {
        code: String(plan['方案编号'] ?? ''),
        status: String(plan.status ?? ''),
        scopesText: scopeList.map((scope) => `${scope.name}(${scope.construction}/${scope.acceptance})`).join('、'),
        scopeList,
      }
    })
  } catch {
    // 方案下拉加载失败不阻断登记，后端仍会强校验原方案。
    planOptions.value = []
  }
}

function resetFilters() {
  filters.value = {}
  void reload()
}

async function exportRows() {
  errorMessage.value = ''
  try {
    await downloadEntries(meta.key, filters.value)
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '导出失败'
  }
}

function openCreate() {
  createValues.value = Object.fromEntries(meta.fields.map((field) => [field, '']))
  errorMessage.value = ''
  formError.value = ''
  noticeMessage.value = ''
  if (meta.key === 'accept') void loadPlanOptions()
  showCreate.value = true
}

function buildSubmitValues(): Record<string, string | unknown[]> {
  const payload: Record<string, string | unknown[]> = { ...createValues.value }
  for (const field of meta.jsonFields ?? []) {
    const raw = String(payload[field] ?? '').trim()
    if (!raw) {
      payload[field] = []
      continue
    }
    try {
      payload[field] = JSON.parse(raw)
    } catch {
      throw new Error(`字段「${field}」不是合法 JSON，请按示例填写数组结构`)
    }
  }
  return payload
}

async function submitCreate() {
  creating.value = true
  errorMessage.value = ''
  formError.value = ''
  try {
    const values = buildSubmitValues()
    const result = await createEntry(meta.key, values as Record<string, string>)
    if (!result.ok) throw new Error(result.message)
    showCreate.value = false
    noticeMessage.value = result.message || `${meta.entity}已登记`
    await reload()
    if (meta.key === 'accept') await loadPlanOptions()
  } catch (error) {
    const message = error instanceof Error ? error.message : '登记失败'
    formError.value = message
    errorMessage.value = message
  } finally {
    creating.value = false
  }
}

async function runAction(action: string, row: EntryRow) {
  errorMessage.value = ''
  noticeMessage.value = ''
  try {
    const result = await applyAction(meta.key, Number(row.id), action)
    if (!result.ok) throw new Error(result.message)
    noticeMessage.value = result.message || `动作「${action}」已完成`
    await reload()
  } catch (error) {
    errorMessage.value = error instanceof Error ? error.message : '操作失败'
  }
}

let requestNumber = 0
async function reload() {
  const current = ++requestNumber
  errorMessage.value = ''
  try {
    const payload = await listEntries(meta.key, filters.value)
    if (current !== requestNumber) return
    rows.value = payload.items
    total.value = payload.total
  } catch (error) {
    if (current === requestNumber) errorMessage.value = error instanceof Error ? error.message : '业务列表读取失败'
  }
}

onMounted(() => {
  void reload()
  if (meta.key === 'accept') void loadPlanOptions()
})
</script>
